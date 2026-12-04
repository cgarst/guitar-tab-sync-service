#!/bin/sh
# Build the Android app: android/build.sh [gradle option ...]
# A debug APK, or a signed release one when ANDROID_KEYSTORE_FILE, ANDROID_KEYSTORE_PASSWORD and ANDROID_KEY_ALIAS (and
# ANDROID_KEY_PASSWORD, if it differs) are set. -PversionName=... and -PversionCode=... number it.
# Needs the Android SDK with NDK 27.2.12479018, JDK 21 (JAVA_HOME), Python 3.14 (BUILD_PYTHON) and Rust with the
# aarch64-linux-android target.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
if [ -f "$HERE/app/src/main/jniLibs/arm64-v8a/libffmpeg.so" ]; then sh "$HERE/native/build.sh" separator
else sh "$HERE/native/build.sh"; fi
python3 "$HERE/prepare.py"
if [ -n "${ANDROID_KEYSTORE_FILE:-}" ]; then type=release task=assembleRelease; else type=debug task=assembleDebug; fi
cd "$HERE" && ./gradlew $task --console=plain "$@"
ls -l "$HERE/app/build/outputs/apk/$type/"*.apk
