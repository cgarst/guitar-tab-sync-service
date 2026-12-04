//! The desktop shell: it starts the bundled Python server on a loopback port, shows its web pages in a window, and ends
//! the server (and with it any running job) when the app quits. All the work is done by `app/` in Python.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod channels;
mod prefs;
mod updates;

use std::{
    fs,
    io::{Read, Write},
    net::{TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};

use serde::{Deserialize, Serialize};
use tauri::{
    webview::{DownloadEvent, NewWindowResponse},
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
};
use tauri_plugin_opener::OpenerExt;

use crate::channels::Channel;

/// The port tried first. Not 8000, which many local servers take, or 8080 (the Docker service's).
const DEFAULT_PORT: u16 = 47810;

/// `settings.json` in the app's config folder. Written with these defaults on first start. The Settings and Updates dialogs
/// change it.
/// The port and token are kept so that an address copied into another app (MajesticTab) keeps working.
#[derive(Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    port: u16,
    /// None until the first start makes one. Empty turns the token off.
    token: Option<String>,
    /// What separates the stems: empty uses the GPU where there is one, "cpu" does not.
    stems_device: String,
    youtube_proxy_url: String,
    /// Where downloaded files go; empty means "Tab Sync" in the Downloads folder.
    download_dir: String,
    /// Minutes after a job finishes until its files, or the job itself, are deleted. 0 keeps them.
    file_ttl_minutes: u64,
    job_ttl_minutes: u64,
    /// The "Open in" button on a finished job. No button when the template is empty.
    open_link_template: String,
    open_link_label: String,
    /// "alpha", "beta" or "stable": the least stable build to update to. Empty until the first start, which fills in the
    /// channel of the installed build.
    update_channel: String,
    /// Whether to look for updates by itself. Installing always asks.
    check_updates: bool,
}

impl Settings {
    /// Empty when the server asks for none.
    fn token(&self) -> &str {
        self.token.as_deref().unwrap_or_default()
    }
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            port: DEFAULT_PORT,
            token: None,
            stems_device: String::new(),
            youtube_proxy_url: String::new(),
            download_dir: String::new(),
            file_ttl_minutes: 0,
            job_ttl_minutes: 0,
            open_link_template: prefs::MAJESTICTAB_TEMPLATE.into(),
            open_link_label: prefs::MAJESTICTAB_LABEL.into(),
            update_channel: String::new(),
            check_updates: true,
        }
    }
}

/// Where the server listens, once the settings are read.
struct Address {
    port: u16,
    token: String,
}

#[derive(Default)]
struct Server(Mutex<Option<Child>>);

fn load_settings(dir: &Path) -> Result<Settings, String> {
    let path = dir.join("settings.json");
    let mut settings: Settings = match fs::read_to_string(&path) {
        Ok(text) => serde_json::from_str(&text).map_err(|e| format!("{} is not valid: {e}", path.display()))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Settings::default(),
        Err(e) => return Err(format!("cannot read {}: {e}", path.display())),
    };
    if settings.token.is_none() {
        settings.token = Some(new_token()?);
    }
    if TcpListener::bind(("127.0.0.1", settings.port)).is_err() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).map_err(|e| format!("no free port: {e}"))?;
        settings.port = listener.local_addr().map_err(|e| e.to_string())?.port();
    }
    fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    write_private(&path, &serde_json::to_string_pretty(&settings).map_err(|e| e.to_string())?)
        .map_err(|e| format!("cannot write {}: {e}", path.display()))?;
    Ok(settings)
}

fn new_token() -> Result<String, String> {
    let mut bytes = [0u8; 24];
    getrandom::fill(&mut bytes).map_err(|e| format!("no random numbers: {e}"))?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// The channel and whether to check by itself. A new installation is put on its own build's channel, and that is saved,
/// so that moving to a more stable build later does not change the channel.
fn update_preferences(app: &AppHandle, build: Channel) -> (Channel, bool) {
    let read = app.path().app_config_dir().ok().and_then(|dir| fs::read_to_string(dir.join("settings.json")).ok());
    let settings: Settings = read.and_then(|text| serde_json::from_str(&text).ok()).unwrap_or_default();
    let channel = Channel::parse(&settings.update_channel).unwrap_or(build);
    if settings.update_channel.is_empty() {
        let _ = save_update_preferences(app, channel, settings.check_updates);
    }
    (channel, settings.check_updates)
}

fn save_update_preferences(app: &AppHandle, channel: Channel, automatic: bool) -> Result<(), String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    write_update_preferences(&dir.join("settings.json"), channel, automatic)
}

fn write_update_preferences(path: &Path, channel: Channel, automatic: bool) -> Result<(), String> {
    change_settings(path, [("update_channel".into(), channel.name().into()), ("check_updates".into(), automatic.into())])
}

/// Only the given values change: anything else the user has edited since the start stays.
fn change_settings(path: &Path, changes: impl IntoIterator<Item = (String, serde_json::Value)>) -> Result<(), String> {
    let text = fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let mut settings: serde_json::Map<String, serde_json::Value> =
        serde_json::from_str(&text).map_err(|e| format!("{} is not valid: {e}", path.display()))?;
    settings.extend(changes);
    let text = serde_json::to_string_pretty(&settings).map_err(|e| e.to_string())?;
    write_private(path, &text).map_err(|e| format!("cannot write {}: {e}", path.display()))
}

/// The settings hold the token, so only this user may read them.
fn write_private(path: &Path, text: &str) -> std::io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path)?.write_all(text.as_bytes())
}

/// Tauri's resource folder on Windows is a `\\?\` path, which Python and ffmpeg do not all accept.
fn plain(path: PathBuf) -> PathBuf {
    match path.to_str().and_then(|s| s.strip_prefix(r"\\?\")) {
        Some(rest) if !rest.starts_with("UNC\\") => PathBuf::from(rest),
        _ => path,
    }
}

fn start_server(app: &AppHandle, settings: &Settings) -> Result<(Child, PathBuf), String> {
    let runtime = plain(app.path().resource_dir().map_err(|e| e.to_string())?).join("runtime");
    let python = runtime.join(if cfg!(windows) { "python/python.exe" } else { "python/bin/python3.12" });
    let data = plain(app.path().app_local_data_dir().map_err(|e| e.to_string())?);
    fs::create_dir_all(&data).map_err(|e| e.to_string())?;
    let log_path = data.join("server.log");
    let log = fs::File::create(&log_path).map_err(|e| e.to_string())?;

    let mut paths = vec![runtime.join("bin")];
    paths.extend(std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default()));
    let path = std::env::join_paths(paths).map_err(|e| e.to_string())?;
    let base = format!("http://127.0.0.1:{}", settings.port);

    let mut command = Command::new(&python);
    command
        .arg(runtime.join("app/server.py"))
        .current_dir(&data)
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .env("PATH", path)
        .env("PYTHONUTF8", "1")
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONNOUSERSITE", "1")
        // Writing __pycache__ into the app bundle would break its signature.
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("DATA_DIR", &data)
        .env("UPSTREAM_DIR", runtime.join("upstream"))
        .env("UPSTREAM_PYTHON", &python)
        .env("HOST", "127.0.0.1")
        .env("PORT", settings.port.to_string())
        .env("PUBLIC_BASE_URL", &base)
        .env("AUTH_TOKEN", settings.token())
        .env("STEMS_ENABLED", "1")
        .env("STEMS_DEVICE", &settings.stems_device)
        .env("STEMS_BIN", runtime.join(if cfg!(windows) { "bin/stems.exe" } else { "bin/stems" }))
        .env("YOUTUBE_PROXY_URL", &settings.youtube_proxy_url)
        .env("FILE_TTL_MINUTES", settings.file_ttl_minutes.to_string())
        .env("JOB_TTL_MINUTES", settings.job_ttl_minutes.to_string())
        .env("OPEN_LINK_TEMPLATE", &settings.open_link_template)
        .env("OPEN_LINK_LABEL", &settings.open_link_label)
        .env("GPSYNC_DESKTOP", "1")
        .env("GPSYNC_EXIT_ON_STDIN_EOF", "1")
        .stdin(Stdio::piped())
        .stdout(log.try_clone().map_err(|e| e.to_string())?)
        .stderr(log);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let child = command.spawn().map_err(|e| format!("cannot start {}: {e}", python.display()))?;
    Ok((child, log_path))
}

/// Closing the server's standard input asks it to end its jobs and exit; it is killed only if it does not.
fn stop_server(app: &AppHandle) {
    let Some(mut child) = app.state::<Server>().0.lock().unwrap().take() else { return };
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if !matches!(child.try_wait(), Ok(None)) {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Whether our server answers: only it says "ok" to /healthz with this token's release field.
fn healthy(port: u16, token: &str) -> bool {
    let Ok(mut stream) = TcpStream::connect(("127.0.0.1", port)) else { return false };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let request = format!("GET /healthz?token={token} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
    let mut reply = String::new();
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    // The connection stays open (keep-alive) on some replies, so a read timeout after the body is not a failure.
    let mut buffer = [0u8; 1024];
    while let Ok(n) = stream.read(&mut buffer) {
        if n == 0 {
            break;
        }
        reply.push_str(&String::from_utf8_lossy(&buffer[..n]));
        if reply.contains("\"release\"") {
            return true;
        }
    }
    false
}

/// One request to our server: the body of its reply.
fn fetch(port: u16, path: &str) -> Option<String> {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    let request = format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
    stream.write_all(request.as_bytes()).ok()?;
    let mut reply = Vec::new();
    // A timeout after the whole body has arrived is not a failure.
    let _ = stream.read_to_end(&mut reply);
    String::from_utf8(reply).ok()?.split_once("\r\n\r\n").map(|(_, body)| body.to_string())
}

/// How many jobs quitting now would stop. 0 when the server does not answer.
fn active_jobs(app: &AppHandle) -> u64 {
    let Some((port, token)) = app.try_state::<Address>().map(|a| (a.port, a.token.clone())) else { return 0 };
    fetch(port, &format!("/healthz?token={token}"))
        .and_then(|body| serde_json::from_str::<serde_json::Value>(&body).ok())
        .and_then(|health| health["active"].as_u64())
        .unwrap_or(0)
}

/// After an update that failed to install: Windows has stopped the server by then.
fn restart_server_if_stopped(app: &AppHandle) {
    if app.state::<Server>().0.lock().unwrap().is_some() {
        return;
    }
    let Some(window) = app.get_webview_window("main") else { return };
    let Ok(config) = app.path().app_config_dir() else { return };
    match load_settings(&config).and_then(|s| start_server(app, &s).map(|started| (s, started))) {
        Ok((settings, (child, log))) => {
            *app.state::<Server>().0.lock().unwrap() = Some(child);
            open_when_ready(app.clone(), window, settings.port, settings.token().into(), log);
        }
        Err(message) => show_error(&window, &message),
    }
}

fn show_error(window: &WebviewWindow, message: &str) {
    let text = serde_json::to_string(message).unwrap_or_default();
    // The loading page may still be loading, so retry until its element is there.
    let _ = window.eval(format!(
        "(function f(){{var m=document.getElementById('msg');m?m.textContent={text}:setTimeout(f,100)}})()"
    ));
}

/// Wait for the server, then show it in the window.
fn open_when_ready(app: AppHandle, window: WebviewWindow, port: u16, token: String, log: PathBuf) {
    thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(90);
        loop {
            let exited = match app.state::<Server>().0.lock().unwrap().as_mut() {
                Some(child) => !matches!(child.try_wait(), Ok(None)),
                None => return, // quitting
            };
            if !exited && healthy(port, &token) {
                break;
            }
            if exited || Instant::now() > deadline {
                show_error(&window, &format!("Tab Sync could not start. Details are in\n{}", log.display()));
                // A newer version may be the cure, and the loading page can install it.
                return updates::check(&app);
            }
            thread::sleep(Duration::from_millis(200));
        }
        if let Ok(url) = Url::parse(&format!("http://127.0.0.1:{port}/?token={token}")) {
            let _ = window.navigate(url);
        }
    });
}

/// Web pages, MajesticTab links and the "Open in" button's own kind of link open outside the app. Nothing else is passed
/// to the system.
fn open_outside(app: &AppHandle, url: &Url) {
    let button = app.try_state::<prefs::LinkScheme>().is_some_and(|s| s.0 == url.scheme());
    if button || matches!(url.scheme(), "http" | "https" | "majestictab") {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

/// `dir/name`, or `dir/name (2)` and so on when that exists.
fn unused_path(dir: &Path, name: &str) -> PathBuf {
    let first = dir.join(name);
    if !first.exists() {
        return first;
    }
    let (stem, ext) = match name.rsplit_once('.') {
        Some((stem, ext)) => (stem, format!(".{ext}")),
        None => (name, String::new()),
    };
    (2..)
        .map(|n| dir.join(format!("{stem} ({n}){ext}")))
        .find(|p| !p.exists())
        .unwrap()
}

fn create_window(app: &AppHandle, port: u16) -> tauri::Result<WebviewWindow> {
    let navigation = app.clone();
    let new_window = app.clone();
    let downloads = app.clone();
    let saved: Mutex<Vec<(String, PathBuf)>> = Mutex::new(Vec::new());
    WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
        .title("Tab Sync")
        .inner_size(820.0, 860.0)
        .min_inner_size(420.0, 480.0)
        // It should feel like an app, not a web page: no pinch or Ctrl+wheel zoom, no highlighting of its text.
        .zoom_hotkeys_enabled(false)
        .initialization_script(include_str!("page.js"))
        .on_navigation(move |url| {
            let ours = url.scheme() == "tauri"
                || url.scheme() == "about"
                || url.host_str() == Some("tauri.localhost")
                || (url.scheme() == "http" && url.host_str() == Some("127.0.0.1") && url.port() == Some(port));
            if !ours {
                open_outside(&navigation, url);
            }
            ours
        })
        .on_new_window(move |url, _| {
            open_outside(&new_window, &url);
            NewWindowResponse::Deny
        })
        .on_download(move |_, event| {
            match event {
                DownloadEvent::Requested { url, destination } => {
                    let name = destination.file_name().map(|n| n.to_string_lossy().into_owned());
                    let name = name.filter(|n| !n.is_empty()).unwrap_or_else(|| "download".into());
                    let download_dir = downloads.state::<prefs::DownloadDir>().0.lock().unwrap().clone();
                    if fs::create_dir_all(&download_dir).is_err() {
                        return false;
                    }
                    *destination = unused_path(&download_dir, &name);
                    saved.lock().unwrap().push((url.to_string(), destination.clone()));
                }
                DownloadEvent::Finished { url, success, .. } => {
                    // macOS does not report the path here, so it is remembered from the request.
                    let mut saved = saved.lock().unwrap();
                    if let Some(i) = saved.iter().position(|(u, _)| *u == url.as_str()) {
                        let (_, path) = saved.remove(i);
                        if success {
                            let _ = downloads.opener().reveal_item_in_dir(path);
                        }
                    }
                }
                _ => {}
            }
            true
        })
        .build()
}

fn setup(app: &AppHandle) -> Result<(), String> {
    let config = app.path().app_config_dir().map_err(|e| e.to_string())?;
    let settings = load_settings(&config);
    let chosen = settings.as_ref().map(|s| s.download_dir.as_str()).unwrap_or_default();
    app.manage(prefs::DownloadDir(Mutex::new(prefs::download_dir(app, chosen)?)));
    let port = settings.as_ref().map(|s| s.port).unwrap_or(DEFAULT_PORT);
    if let Ok(s) = &settings {
        app.manage(Address { port, token: s.token().into() });
        if let Some(scheme) = prefs::scheme(&s.open_link_template) {
            app.manage(prefs::LinkScheme(scheme));
        }
    }
    updates::start(app, port)?;
    prefs::allow(app, port)?;
    let window = create_window(app, port).map_err(|e| e.to_string())?;
    match settings.and_then(|s| start_server(app, &s).map(|started| (s, started))) {
        Ok((settings, (child, log))) => {
            *app.state::<Server>().0.lock().unwrap() = Some(child);
            open_when_ready(app.clone(), window, settings.port, settings.token().into(), log);
        }
        Err(message) => {
            show_error(&window, &message);
            updates::check(app);
        }
    }
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        // Not the plugin's own link script: it cancels the click and calls a command the server's pages may not use.
        // Left alone, such links reach on_new_window.
        .plugin(tauri_plugin_opener::Builder::new().open_js_links_on_click(false).build())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![
            updates::update_status,
            updates::update_settings,
            updates::update_check,
            updates::update_install,
            prefs::prefs_get,
            prefs::prefs_save,
            prefs::prefs_pick_folder
        ])
        .manage(Server::default())
        .setup(|app| Ok(setup(app.handle())?))
        .build(tauri::generate_context!())
        .expect("the app could not start")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                stop_server(app);
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn changing_the_channel_keeps_other_settings() {
        let dir = std::env::temp_dir().join(format!("tabsync-channel-{}", std::process::id()));
        let first = load_settings(&dir).unwrap();
        assert!(first.update_channel.is_empty() && first.check_updates);
        let path = dir.join("settings.json");
        fs::write(&path, r#"{"token": "abc", "mine": 1}"#).unwrap();
        write_update_preferences(&path, Channel::Beta, false).unwrap();
        let text = fs::read_to_string(&path).unwrap();
        let saved: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(saved, serde_json::json!({"token": "abc", "mine": 1, "update_channel": "beta", "check_updates": false}));
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_taken_name_gets_a_number() {
        let dir = std::env::temp_dir().join(format!("tabsync-test-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        assert_eq!(unused_path(&dir, "a.gp"), dir.join("a.gp"));
        fs::write(dir.join("a.gp"), "").unwrap();
        assert_eq!(unused_path(&dir, "a.gp"), dir.join("a (2).gp"));
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_extended_length_prefix_is_removed() {
        assert_eq!(plain(PathBuf::from(r"\\?\C:\x")), PathBuf::from(r"C:\x"));
        assert_eq!(plain(PathBuf::from("/a/b")), PathBuf::from("/a/b"));
    }

    #[test]
    fn settings_keep_their_token_and_move_off_a_taken_port() {
        let dir = std::env::temp_dir().join(format!("tabsync-settings-{}", std::process::id()));
        let first = load_settings(&dir).unwrap();
        assert_eq!(first.token().len(), 48);
        let _taken = TcpListener::bind(("127.0.0.1", first.port)).unwrap();
        let second = load_settings(&dir).unwrap();
        assert_eq!(second.token, first.token);
        assert_ne!(second.port, first.port);
        change_settings(&dir.join("settings.json"), [("token".into(), "".into())]).unwrap();
        assert_eq!(load_settings(&dir).unwrap().token(), "", "a cleared token stays cleared");
        fs::remove_dir_all(dir).unwrap();
    }
}
