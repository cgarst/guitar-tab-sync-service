#!/usr/bin/env python3
"""Assemble what the desktop app bundles, in src-tauri/runtime/: `python3 desktop/fetch_runtime.py`.

    python/    a standalone CPython with the downloader's requirements
    upstream/  the pinned tab and audio downloader release
    app/       this repository's app/
    bin/       ffmpeg, ffprobe, deno
    licenses/  their notices

Every download is pinned. Archives are checked against a SHA-256; the downloader is pinned to a commit. On macOS ffmpeg is
built from source first (build_ffmpeg_macos.sh); on Windows an LGPL build is downloaded.
"""
import hashlib
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUNTIME = HERE / "src-tauri" / "runtime"
CACHE = HERE / ".cache"

UPSTREAM_REPO = "teaqu/guitar-pro-youtube-sync"
UPSTREAM_TAG = "v1.2.2"
UPSTREAM_COMMIT = "7fadb6854e55f1531da090790f683b5f4ddece30"

PYTHON_RELEASE = "20261201"
PYTHON_VERSION = "3.12.16"
DENO_VERSION = "v2.9.8"
TARGETS = {  # (system, machine) -> (target triple, Python SHA-256, Deno SHA-256)
    ("Darwin", "arm64"): ("aarch64-apple-darwin", "36a3944fac60849b70a557f7b3ae6bbe71ffd8776a903b836e9517067de83f65",
                          "9f0bf660393da2eaff044cdc7444cb08c73f235849b61d224d825a194ce7c98e"),
    ("Darwin", "x86_64"): ("x86_64-apple-darwin", "67787e702e1deee0e5b718668371b122ae3df669298890c47a5a1b03874b1607",
                           "4b2f5edd2639b7470f034238b321d7002d8dfb4726d8558f52c17afac370eb2c"),
    ("Windows", "AMD64"): ("x86_64-pc-windows-msvc", "952f83b16f7e8023bac5e1c48dba9e4c1b9a14d63341eb5433c05869093acb97",
                           "cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf"),
}
WINDOWS_FFMPEG = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"
                  "ffmpeg-n8.1.3-1018-g945159fc5b-win64-lgpl-8.1.zip",
                  "a38f0e8a61686838186ac51e7b81afe3e23a5950b5e9346b38114689da8e02bc")


def fetch(url, sha256=None):
    CACHE.mkdir(exist_ok=True)
    dest = CACHE / url.rsplit("/", 1)[-1]
    if not dest.is_file():
        print(f"downloading {url}", flush=True)
        part = dest.with_name(dest.name + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "gpsync-build"})
        with urllib.request.urlopen(req, timeout=300) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f)
        part.replace(dest)
    if sha256:
        got = hashlib.sha256(dest.read_bytes()).hexdigest()
        if got != sha256:
            dest.unlink()
            sys.exit(f"checksum mismatch for {url}: {got}")
    return dest


def unpack(archive, into):
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall(into)
    else:
        with tarfile.open(archive) as t:
            t.extractall(into, filter="data")


def main():
    key = (platform.system(), platform.machine())
    if key not in TARGETS:
        sys.exit(f"no desktop build for {key}")
    triple, python_sha, deno_sha = TARGETS[key]
    windows = key[0] == "Windows"
    exe = ".exe" if windows else ""
    shutil.rmtree(RUNTIME, ignore_errors=True)
    bin_dir, licenses = RUNTIME / "bin", RUNTIME / "licenses"
    bin_dir.mkdir(parents=True)
    licenses.mkdir()

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)

        unpack(fetch("https://github.com/astral-sh/python-build-standalone/releases/download/"
                     f"{PYTHON_RELEASE}/cpython-{PYTHON_VERSION}+{PYTHON_RELEASE}-{triple}-install_only_stripped.tar.gz",
                     python_sha), tmp / "py")
        shutil.move(tmp / "py" / "python", RUNTIME / "python")

        # The tarball of a commit has a fixed content; the file name in the cache carries the commit.
        archive = fetch(f"https://github.com/{UPSTREAM_REPO}/archive/{UPSTREAM_COMMIT}.tar.gz")
        unpack(archive, tmp / "up")
        (top,) = (tmp / "up").iterdir()
        shutil.copytree(top, RUNTIME / "upstream", ignore=shutil.ignore_patterns(".github", "tests", "scripts"))
        (RUNTIME / "upstream" / ".release").write_text(UPSTREAM_TAG)
        shutil.copy(top / "LICENSE", licenses / "guitar-pro-youtube-sync.txt")

        unpack(fetch(f"https://github.com/denoland/deno/releases/download/{DENO_VERSION}/deno-{triple}.zip", deno_sha),
               tmp / "deno")
        shutil.copy(tmp / "deno" / f"deno{exe}", bin_dir / f"deno{exe}")
        shutil.copy(fetch(f"https://raw.githubusercontent.com/denoland/deno/{DENO_VERSION}/LICENSE.md"), licenses / "deno.md")

        if windows:
            unpack(fetch(*WINDOWS_FFMPEG), tmp / "ff")
            (top,) = (tmp / "ff").iterdir()
            for name in ("ffmpeg.exe", "ffprobe.exe"):
                shutil.copy(top / "bin" / name, bin_dir / name)
            shutil.copy(top / "LICENSE.txt", licenses / "ffmpeg.txt")
            (licenses / "ffmpeg-source.txt").write_text(f"ffmpeg and ffprobe are the LGPL build from\n{WINDOWS_FFMPEG[0]}\n"
                                                        "built by https://github.com/BtbN/FFmpeg-Builds from https://ffmpeg.org sources.\n")
        else:
            built = CACHE / f"ffmpeg-macos-{key[1]}"
            if not (built / "ffmpeg").is_file():
                subprocess.run(["sh", str(HERE / "build_ffmpeg_macos.sh"), str(built)], check=True)
            for name in ("ffmpeg", "ffprobe"):
                shutil.copy(built / name, bin_dir / name)
            for f in built.glob("*.txt"):
                shutil.copy(f, licenses / f.name)

    for f in bin_dir.iterdir():
        f.chmod(0o755)
    python = RUNTIME / "python" / ("python.exe" if windows else "bin/python3.12")
    subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-compile",
                    "--no-warn-script-location", "-r", str(RUNTIME / "upstream" / "requirements.txt")], check=True)
    shutil.copytree(ROOT / "app", RUNTIME / "app", ignore=shutil.ignore_patterns("__pycache__", "entrypoint.sh", "update.py"))
    for cache in list(RUNTIME.rglob("__pycache__")):
        shutil.rmtree(cache, ignore_errors=True)
    if not windows:  # the bundler follows links and would copy the interpreter once per name
        for link in [p for p in (RUNTIME / "python").rglob("*") if p.is_symlink()]:
            link.unlink()
    print(f"runtime ready in {RUNTIME}")


if __name__ == "__main__":
    main()
