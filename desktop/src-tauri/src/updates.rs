//! The updater. Each channel has a manifest in the repository's `update-manifests` branch; `channels.rs` picks among
//! them. The app checks at start and every few hours, and installs only when asked. The web pages (and the loading page, if the
//! server cannot start) drive it through the four commands at the foot of this file.

use std::{
    sync::{Mutex, MutexGuard},
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use semver::Version;
use serde::Serialize;
use tauri::{ipc::CapabilityBuilder, AppHandle, Manager, Url};
use tauri_plugin_updater::{Error, Update, UpdaterExt};

use crate::channels::{self, Answer, Channel, Release};

/// Where the manifests are, as `<channel>.json`. A test build can point elsewhere when it is compiled.
const MANIFESTS: &str = match option_env!("TABSYNC_UPDATE_BASE") {
    Some(base) => base,
    None => "https://raw.githubusercontent.com/cgarst/guitar-tab-sync-service/update-manifests",
};
const CHECK_EVERY: Duration = Duration::from_secs(4 * 60 * 60);
const COMMANDS: [&str; 4] = ["update_status", "update_settings", "update_check", "update_install"];

#[derive(Clone, Copy, Default, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Phase {
    #[default]
    Idle,
    Checking,
    Downloading,
    Installing,
}

#[derive(Clone, Serialize)]
pub struct Offer {
    version: String,
    channel: Channel,
    notes: String,
}

#[derive(Clone, Serialize)]
pub struct Status {
    version: String,
    channel: Channel,
    automatic: bool,
    phase: Phase,
    percent: Option<u8>,
    checked: bool,
    update: Option<Offer>,
    switch_to: Option<Offer>,
    latest: Option<String>,
    /// Jobs that installing now would stop; set when an install was held back because of them.
    busy: u64,
    error: Option<String>,
}

struct Inner {
    status: Status,
    found: Option<Update>,
    /// A downloaded package that is waiting for jobs to finish, and its version.
    package: Option<(String, Vec<u8>)>,
}

pub struct Updates(Mutex<Inner>);

/// Whether a check, download or install is under way.
pub fn busy(app: &AppHandle) -> bool {
    inner(app).status.phase != Phase::Idle
}

fn inner(app: &AppHandle) -> MutexGuard<'_, Inner> {
    app.state::<Updates>().inner().0.lock().unwrap()
}

/// Reads the settings, gives the pages the right to call the commands, and starts checking.
pub fn start(app: &AppHandle, port: u16) -> Result<(), String> {
    let version = app.package_info().version.clone();
    let (channel, automatic) = crate::update_preferences(app, Channel::of(&version));
    let status = Status {
        version: version.to_string(),
        channel,
        automatic,
        phase: Phase::Idle,
        percent: None,
        checked: false,
        update: None,
        switch_to: None,
        latest: None,
        busy: 0,
        error: None,
    };
    app.manage(Updates(Mutex::new(Inner { status, found: None, package: None })));

    // The server's pages are remote to Tauri. They, on our own port only, may call these commands and nothing else.
    let mut capability = CapabilityBuilder::new("updates").window("main").remote(format!("http://127.0.0.1:{port}/*"));
    for command in COMMANDS {
        capability = capability.permission(format!("allow-{}", command.replace('_', "-")));
    }
    app.add_capability(capability).map_err(|e| e.to_string())?;

    let app = app.clone();
    thread::spawn(move || loop {
        if inner(&app).status.automatic {
            check(&app);
        }
        thread::sleep(CHECK_EVERY);
    });
    Ok(())
}

/// Starts a check in the background, unless one or an install is under way.
pub fn check(app: &AppHandle) {
    let (current, chosen) = {
        let mut inner = inner(app);
        if inner.status.phase != Phase::Idle {
            return;
        }
        inner.status.phase = Phase::Checking;
        inner.status.error = None;
        let Ok(current) = Version::parse(&inner.status.version) else { return };
        (current, inner.status.channel)
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let mut answers = Vec::new();
        let mut found = Vec::new();
        for channel in channels::ALL {
            let (answer, update) = ask(&app, channel).await;
            answers.push((channel, answer));
            found.extend(update.map(|u| (channel, u)));
        }
        let now = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0);
        let decision = channels::decide(&current, chosen, &answers, now);

        let mut inner = inner(&app);
        inner.status.phase = Phase::Idle;
        inner.status.checked = true;
        inner.status.busy = 0;
        match decision {
            Ok(decision) => {
                let offer = |channel: Channel| {
                    let (_, u) = found.iter().find(|(c, _)| *c == channel)?;
                    Some(Offer { version: u.version.clone(), channel, notes: u.body.clone().unwrap_or_default() })
                };
                inner.status.update = decision.update.and_then(offer);
                inner.status.switch_to = decision.switch_to.and_then(offer);
                inner.status.latest = decision.latest.map(|v| v.to_string());
                inner.found = decision.update.and_then(|channel| found.into_iter().find(|(c, _)| *c == channel)).map(|(_, u)| u);
            }
            // What an earlier check found stays on offer.
            Err(why) => inner.status.error = Some(why),
        }
    });
}

async fn ask(app: &AppHandle, channel: Channel) -> (Answer, Option<Update>) {
    let exiting = app.clone();
    let updater = Url::parse(&format!("{MANIFESTS}/{}.json", channel.name()))
        .map_err(|e| e.to_string())
        .and_then(|url| {
            app.updater_builder()
                .endpoints(vec![url])
                .map_err(|e| e.to_string())?
                // Every release is returned, newer or not: its age says whether the channel is still alive.
                .version_comparator(|_, _| true)
                .timeout(Duration::from_secs(30))
                // Windows only: the installer is started and this process ends at once. The bundled Python must be gone
                // by then, or its files cannot be replaced.
                .on_before_exit(move || {
                    crate::stop_server(&exiting);
                    exiting.cleanup_before_exit();
                })
                .build()
                .map_err(|e| e.to_string())
        });
    let result = match updater {
        Ok(updater) => updater.check().await,
        Err(why) => return (Answer::Failed(why), None),
    };
    match result {
        Ok(Some(update)) => match Version::parse(&update.version) {
            Ok(version) => {
                let release = Release {
                    version,
                    published: update.date.map(|d| d.unix_timestamp()),
                    retired: update.raw_json["retired"].as_bool().unwrap_or(false),
                };
                (Answer::Found(release), Some(update))
            }
            Err(e) => (Answer::Failed(e.to_string()), None),
        },
        // ReleaseNotFound is what an unsuccessful HTTP status gives, such as 404 for a channel never published.
        Ok(None) | Err(Error::ReleaseNotFound | Error::TargetNotFound(_) | Error::TargetsNotFound(_)) => (Answer::Empty, None),
        Err(e) => (Answer::Failed(e.to_string()), None),
    }
}

/// Downloads the update, then installs it and restarts. Unless `force`, it stops short while jobs are running.
fn install(app: &AppHandle, force: bool) {
    let (update, package) = {
        let mut inner = inner(app);
        if inner.status.phase != Phase::Idle {
            return;
        }
        let Some(update) = inner.found.clone() else { return };
        let package = inner.package.take().filter(|(version, _)| *version == update.version).map(|(_, bytes)| bytes);
        inner.status.phase = Phase::Downloading;
        inner.status.percent = None;
        inner.status.error = None;
        (update, package)
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let package = match package {
            Some(bytes) => Ok(bytes),
            None if !force && held_back(&app) => return,
            None => {
                let (progress, mut got) = (app.clone(), 0u64);
                update
                    .download(
                        move |chunk, total| {
                            got += chunk as u64;
                            inner(&progress).status.percent = total.filter(|t| *t > 0).map(|t| (got * 100 / t).min(100) as u8);
                        },
                        || {},
                    )
                    .await
            }
        };
        let bytes = match package {
            Ok(bytes) => bytes,
            Err(e) => return fail(&app, format!("Could not download the update: {e}")),
        };
        // A job may have started during the download.
        if !force && held_back(&app) {
            inner(&app).package = Some((update.version.clone(), bytes));
            return;
        }
        inner(&app).status.phase = Phase::Installing;
        match update.install(bytes) {
            // Not reached on Windows. Restarting stops the server on the way out.
            Ok(()) => app.request_restart(),
            Err(e) => {
                fail(&app, format!("Could not install the update: {e}"));
                crate::restart_server_if_stopped(&app);
            }
        }
    });
}

fn held_back(app: &AppHandle) -> bool {
    let busy = crate::active_jobs(app);
    if busy > 0 {
        let mut inner = inner(app);
        inner.status.phase = Phase::Idle;
        inner.status.busy = busy;
    }
    busy > 0
}

fn fail(app: &AppHandle, why: String) {
    let mut inner = inner(app);
    inner.status.phase = Phase::Idle;
    inner.status.error = Some(why);
}

#[tauri::command]
pub fn update_status(app: AppHandle) -> Status {
    inner(&app).status.clone()
}

/// Changes the channel or the automatic check, keeps it in settings.json, and checks again.
#[tauri::command]
pub fn update_settings(app: AppHandle, channel: Channel, automatic: bool) -> Result<Status, String> {
    {
        let mut inner = inner(&app);
        if inner.status.phase != Phase::Idle {
            return Err("An update check or install is under way.".into());
        }
        crate::save_update_preferences(&app, channel, automatic)?;
        if inner.status.channel != channel {
            // What was found was for the old channel.
            inner.status.checked = false;
            inner.status.update = None;
            inner.status.switch_to = None;
            inner.status.latest = None;
            inner.status.busy = 0;
            inner.found = None;
        }
        inner.status.channel = channel;
        inner.status.automatic = automatic;
    }
    if !inner(&app).status.checked {
        check(&app);
    }
    Ok(update_status(app))
}

#[tauri::command]
pub fn update_check(app: AppHandle) -> Status {
    check(&app);
    update_status(app)
}

#[tauri::command]
pub fn update_install(app: AppHandle, force: bool) -> Status {
    install(&app, force);
    update_status(app)
}
