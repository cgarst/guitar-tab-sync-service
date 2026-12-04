//! The Settings dialog: the values of `settings.json` that the web pages may change, through the commands at the foot of
//! this file. A new download folder applies at once. The rest are read when the app starts, so saving them restarts it.

use std::{fs, net::TcpListener, path::PathBuf, sync::Mutex};

use serde::{Deserialize, Serialize};
use tauri::{ipc::CapabilityBuilder, AppHandle, Manager, Url};
use tauri_plugin_dialog::DialogExt;

use crate::{Settings, updates};

pub const MAJESTICTAB_TEMPLATE: &str = "majestictab://open?url={url}";
pub const MAJESTICTAB_LABEL: &str = "MajesticTab";
const COMMANDS: [&str; 3] = ["prefs_get", "prefs_save", "prefs_pick_folder"];

/// Where downloaded files go now.
pub struct DownloadDir(pub Mutex<PathBuf>);

/// The kind of link the "Open in" button makes, which may therefore leave the app.
pub struct LinkScheme(pub String);

#[derive(Clone, PartialEq, Serialize, Deserialize)]
pub struct Values {
    /// Empty means "Tab Sync" in the Downloads folder.
    download_dir: String,
    youtube_proxy_url: String,
    file_ttl_minutes: u64,
    job_ttl_minutes: u64,
    open_link_template: String,
    open_link_label: String,
    /// Empty (automatic) or "cpu".
    stems_device: String,
    port: u16,
    /// Empty turns the token off.
    token: String,
}

impl Values {
    fn of(s: &Settings) -> Self {
        Values {
            download_dir: s.download_dir.clone(),
            youtube_proxy_url: s.youtube_proxy_url.clone(),
            file_ttl_minutes: s.file_ttl_minutes,
            job_ttl_minutes: s.job_ttl_minutes,
            open_link_template: s.open_link_template.clone(),
            open_link_label: s.open_link_label.clone(),
            stems_device: s.stems_device.clone(),
            port: s.port,
            token: s.token().into(),
        }
    }

    fn trimmed(mut self) -> Self {
        let texts = [
            &mut self.download_dir,
            &mut self.youtube_proxy_url,
            &mut self.open_link_template,
            &mut self.open_link_label,
            &mut self.stems_device,
            &mut self.token,
        ];
        for text in texts {
            *text = text.trim().to_string();
        }
        self
    }

    /// Whether the app must start again for `new` to apply.
    fn needs_restart(&self, new: &Values) -> bool {
        Values { download_dir: new.download_dir.clone(), ..self.clone() } != *new
    }

    /// Only what changes is checked, so that a value edited into the file by hand does not stop other changes.
    fn check(&self, new: &Values) -> Result<(), String> {
        if new.download_dir != self.download_dir && !new.download_dir.is_empty() && !PathBuf::from(&new.download_dir).is_absolute() {
            return Err("Enter the download folder as a full path.".into());
        }
        if new.youtube_proxy_url != self.youtube_proxy_url && !new.youtube_proxy_url.is_empty() {
            let valid = Url::parse(&new.youtube_proxy_url).is_ok_and(|u| u.has_host());
            if !valid {
                return Err("Enter the proxy as a URL, such as http://user:password@host:port.".into());
            }
        }
        if new.open_link_template != self.open_link_template && !new.open_link_template.is_empty() {
            let template = &new.open_link_template;
            let placeholder = template.contains("{url}") || template.contains("{url_raw}");
            if !placeholder || scheme(template).is_none() {
                return Err("Enter the link as an address that contains {url}, such as myapp://open?url={url}.".into());
            }
        }
        if new.stems_device != self.stems_device && !["", "cpu"].contains(&new.stems_device.as_str()) {
            return Err("Choose Automatic or CPU for separating stems.".into());
        }
        if new.port != self.port {
            if new.port < 1024 {
                return Err("Enter a port from 1024 to 65535.".into());
            }
            if TcpListener::bind(("127.0.0.1", new.port)).is_err() {
                return Err(format!("Port {} is in use. Choose another.", new.port));
            }
        }
        // It goes into addresses as it is.
        if new.token != self.token && !new.token.chars().all(|c| c.is_ascii_alphanumeric() || "-._~".contains(c)) {
            return Err("Use only letters, digits and - . _ ~ in the access token.".into());
        }
        Ok(())
    }
}

/// The scheme of a link template, unless it is one that reads files or runs script.
pub fn scheme(template: &str) -> Option<String> {
    let url = Url::parse(&template.replace("{url_raw}", "x").replace("{url}", "x")).ok()?;
    (!matches!(url.scheme(), "file" | "javascript" | "data")).then(|| url.scheme().to_string())
}

pub fn download_dir(app: &AppHandle, chosen: &str) -> Result<PathBuf, String> {
    if chosen.is_empty() {
        Ok(app.path().download_dir().map_err(|e| e.to_string())?.join("Tab Sync"))
    } else {
        Ok(PathBuf::from(chosen))
    }
}

/// Gives the server's pages, on our own port only, the right to call the commands.
pub fn allow(app: &AppHandle, port: u16) -> Result<(), String> {
    let mut capability = CapabilityBuilder::new("settings").window("main").remote(format!("http://127.0.0.1:{port}/*"));
    for command in COMMANDS {
        capability = capability.permission(format!("allow-{}", command.replace('_', "-")));
    }
    app.add_capability(capability).map_err(|e| e.to_string())
}

fn settings_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(app.path().app_config_dir().map_err(|e| e.to_string())?.join("settings.json"))
}

fn read(app: &AppHandle) -> Result<Settings, String> {
    let path = settings_path(app)?;
    let text = fs::read_to_string(&path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{} is not valid: {e}", path.display()))
}

#[derive(Serialize)]
pub struct Shown {
    values: Values,
    default_download_dir: PathBuf,
}

#[derive(Serialize)]
pub struct Saved {
    /// Jobs that restarting now would stop. When not 0, nothing was saved.
    busy: u64,
    restarting: bool,
}

#[tauri::command]
pub fn prefs_get(app: AppHandle) -> Result<Shown, String> {
    Ok(Shown { values: Values::of(&read(&app)?), default_download_dir: download_dir(&app, "")? })
}

/// Unless `force`, a save that needs a restart is held back while jobs are running.
#[tauri::command]
pub fn prefs_save(app: AppHandle, values: Values, force: bool) -> Result<Saved, String> {
    let old = Values::of(&read(&app)?);
    let new = values.trimmed();
    old.check(&new)?;
    let restart = old.needs_restart(&new);
    if restart {
        if updates::busy(&app) {
            return Err("An update check or install is under way. Try again when it is done.".into());
        }
        let busy = crate::active_jobs(&app);
        if busy > 0 && !force {
            return Ok(Saved { busy, restarting: false });
        }
    }
    let folder = download_dir(&app, &new.download_dir)?;
    if new.download_dir != old.download_dir {
        fs::create_dir_all(&folder).map_err(|e| format!("cannot use {}: {e}", folder.display()))?;
    }
    let changes = serde_json::to_value(&new).map_err(|e| e.to_string())?;
    let path = settings_path(&app)?;
    let serde_json::Value::Object(changes) = changes else { return Err("the settings are not a map".into()) };
    crate::change_settings(&path, changes)?;
    *app.state::<DownloadDir>().0.lock().unwrap() = folder;
    if restart {
        // The server is stopped on the way out.
        app.request_restart();
    }
    Ok(Saved { busy: 0, restarting: restart })
}

/// The system's folder chooser. None when it is closed without a choice.
#[tauri::command]
pub async fn prefs_pick_folder(app: AppHandle) -> Option<PathBuf> {
    let mut dialog = app.dialog().file();
    if let Some(window) = app.get_webview_window("main") {
        dialog = dialog.set_parent(&window);
    }
    dialog.blocking_pick_folder().and_then(|folder| folder.into_path().ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_new_download_folder_applies_without_a_restart() {
        let old = Values::of(&Settings::default());
        let folder = Values { download_dir: "/tmp/x".into(), ..old.clone() };
        assert!(!old.needs_restart(&folder));
        assert!(old.needs_restart(&Values { file_ttl_minutes: 1440, ..folder }));
    }

    #[test]
    fn bad_values_are_refused() {
        let old = Values::of(&Settings::default());
        assert!(old.check(&old).is_ok());
        for bad in [
            Values { download_dir: "relative".into(), ..old.clone() },
            Values { youtube_proxy_url: "nonsense".into(), ..old.clone() },
            Values { open_link_template: "myapp://open".into(), ..old.clone() },
            Values { open_link_template: "file:///{url_raw}".into(), ..old.clone() },
            Values { port: 80, ..old.clone() },
            Values { stems_device: "gpu".into(), ..old.clone() },
            Values { token: "a b&c".into(), ..old.clone() },
        ] {
            assert!(old.check(&bad).is_err());
        }
        let good = Values {
            youtube_proxy_url: "http://user:pw@home.example:18888".into(),
            open_link_template: "myapp://open?url={url}".into(),
            ..old.clone()
        };
        assert!(old.check(&good).is_ok());
        let set = Values { token: "abc".into(), ..old.clone() };
        assert!(set.check(&Values { token: String::new(), ..set.clone() }).is_ok());
        assert!(set.needs_restart(&old));
    }

    #[test]
    fn a_taken_port_is_refused() {
        let taken = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let old = Values::of(&Settings::default());
        assert!(old.check(&Values { port: taken.local_addr().unwrap().port(), ..old.clone() }).is_err());
    }
}
