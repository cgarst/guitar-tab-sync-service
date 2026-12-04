#!/usr/bin/env python3
"""Gather what the APK carries besides native code: `python3 android/prepare.py`, after native/build.sh.

app/src/main/assets/runtime.zip holds this repository's app/, the pinned downloader release (the same one as the desktop
app's) and the licenses; app/src/generated/res/ holds the icon.
"""
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "desktop"))
import fetch_runtime as desktop  # noqa: E402  (the pins and the verified downloads)


def main():
    native_licenses = HERE / "native" / "work" / "licenses"
    if not (native_licenses / "ffmpeg.txt").is_file():
        sys.exit("run android/native/build.sh first")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        runtime = tmp / "runtime"
        licenses = runtime / "licenses"
        shutil.copytree(native_licenses, licenses)
        shutil.copytree(ROOT / "app", runtime / "app", ignore=shutil.ignore_patterns("__pycache__", "entrypoint.sh"))
        archive = desktop.fetch(f"https://github.com/{desktop.UPSTREAM_REPO}/archive/{desktop.UPSTREAM_COMMIT}.tar.gz")
        desktop.unpack(archive, tmp / "up")
        (top,) = (tmp / "up").iterdir()
        shutil.copytree(top, runtime / "upstream", ignore=shutil.ignore_patterns(".github", "tests", "scripts"))
        (runtime / "upstream" / ".release").write_text(desktop.UPSTREAM_TAG)
        shutil.copy(top / "LICENSE", licenses / "guitar-pro-youtube-sync.txt")
        shutil.copy(ROOT / "LICENSE", licenses / "tab-sync.txt")
        desktop.separator_notices(licenses)
        desktop.crate_licenses("aarch64-linux-android", licenses / "stems-crates.txt")

        assets = HERE / "app" / "src" / "main" / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(assets / "runtime.zip", "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(runtime.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(runtime))
    icons = HERE / "app" / "src" / "generated" / "res" / "mipmap-xxxhdpi"
    icons.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "desktop" / "src-tauri" / "icons" / "128x128@2x.png", icons / "ic_launcher.png")
    print(f"assets ready: {(assets / 'runtime.zip').stat().st_size} bytes")


if __name__ == "__main__":
    main()
