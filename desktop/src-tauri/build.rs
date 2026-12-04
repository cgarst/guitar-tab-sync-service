fn main() {
    // Declaring the app's commands gives each a permission, which the capabilities then grant.
    let commands = tauri_build::AppManifest::new().commands(&[
        "update_status",
        "update_settings",
        "update_check",
        "update_install",
        "prefs_get",
        "prefs_save",
        "prefs_pick_folder",
    ]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(commands)).expect("the build script failed");
}
