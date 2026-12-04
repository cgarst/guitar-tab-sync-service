plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

// One version for the desktop and Android apps.
val appVersion = Regex("\"version\":\\s*\"([^\"]+)\"")
    .find(rootProject.file("../desktop/src-tauri/tauri.conf.json").readText())!!.groupValues[1]

// The release key comes from the environment (android/set_github_secrets.sh); without it, release APKs are unsigned.
fun env(name: String) = System.getenv(name)?.takeIf { it.isNotEmpty() }
val keystore = env("ANDROID_KEYSTORE_FILE")

android {
    namespace = "net.zathu.tabsync"
    compileSdk = 36
    defaultConfig {
        applicationId = "net.zathu.tabsync"
        minSdk = 29
        targetSdk = 35
        // CI numbers builds by its run, which only goes up; a local build is below every one of them.
        versionCode = (findProperty("versionCode") as String?)?.toInt() ?: 1
        versionName = (findProperty("versionName") as String?) ?: appVersion
        ndk { abiFilters += "arm64-v8a" }
    }
    signingConfigs {
        if (keystore != null) create("release") {
            storeFile = file(keystore)
            storePassword = env("ANDROID_KEYSTORE_PASSWORD")
            keyAlias = env("ANDROID_KEY_ALIAS")
            keyPassword = env("ANDROID_KEY_PASSWORD") ?: storePassword
        }
    }
    buildTypes { getByName("release") { signingConfig = signingConfigs.findByName("release") } }
    // ffmpeg and QuickJS are programs, so the native libraries have to be unpacked to files.
    packaging { jniLibs { useLegacyPackaging = true } }
    sourceSets["main"].res.srcDir("src/generated/res")
}

chaquopy {
    defaultConfig {
        version = "3.14"
        buildPython(System.getenv("BUILD_PYTHON") ?: "python3.14")
        // What the downloader needs (its requirements.txt), without yt-dlp's extras, which have no Android builds.
        pip {
            install("requests==2.34.2")
            install("certifi")
            install("yt-dlp==2026.11.23")
            install("yt-dlp-ejs==0.8.0")
        }
    }
}
