#!/usr/bin/env python3
"""Assemble what the desktop app bundles, in src-tauri/runtime/: `python3 desktop/fetch_runtime.py`.

    python/    a standalone CPython with the downloader's requirements
    upstream/  the tab and audio downloader
    app/       this repository's app/
    bin/       ffmpeg, ffprobe, deno, and the stem separator (built from separator/ with cargo)
    licenses/  their notices

Downloads are pinned, and archives are checked against a SHA-256. The downloader is pinned to a commit, unless
scripts/upstream.conf names a repository or branch to take the newest commit of. On macOS ffmpeg is built from source
first (build_ffmpeg_macos.sh); on Windows an LGPL build is downloaded. The Mac app is for Apple Silicon only: there is no
prebuilt ONNX Runtime for Intel Macs. The separation model is not bundled; the app downloads it.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUNTIME = HERE / "src-tauri" / "runtime"
CACHE = HERE / ".cache"
UPSTREAM_CONF = ROOT / "scripts" / "upstream.conf"

# What stems.exe and the libraries beside it import from the Visual C++ runtime.
VC_RUNTIME = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_atomic_wait.dll", "vcruntime140.dll", "vcruntime140_1.dll")
# For aligning supplied stems (app/align.py). The last line with wheels for macOS older than 14 only, and the one nearest
# to Android's (android/app/build.gradle.kts).
NUMPY = "numpy==1.26.4"
# The pinned release of the downloader, shared with the Docker image (app/update.py).
PINNED = json.loads((ROOT / "app" / "downloader-pin.json").read_text(encoding="utf-8"))
UPSTREAM_REPO, UPSTREAM_TAG, UPSTREAM_COMMIT = PINNED["repo"], PINNED["tag"], PINNED["commit"]

PYTHON_RELEASE = "20261201"
PYTHON_VERSION = "3.12.16"
DENO_VERSION = "v2.9.8"
TARGETS = {  # (system, machine) -> (target triple, Python SHA-256, Deno SHA-256)
    ("Darwin", "arm64"): ("aarch64-apple-darwin", "36a3944fac60849b70a557f7b3ae6bbe71ffd8776a903b836e9517067de83f65",
                          "9f0bf660393da2eaff044cdc7444cb08c73f235849b61d224d825a194ce7c98e"),
    ("Windows", "AMD64"): ("x86_64-pc-windows-msvc", "952f83b16f7e8023bac5e1c48dba9e4c1b9a14d63341eb5433c05869093acb97",
                           "cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf"),
}
WINDOWS_FFMPEG = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"
                  "ffmpeg-n8.1.3-1018-g945159fc5b-win64-lgpl-8.1.zip",
                  "a38f0e8a61686838186ac51e7b81afe3e23a5950b5e9346b38114689da8e02bc")


def fetch(url, sha256=None):
    return fetch_as(url, url.rsplit("/", 1)[-1], sha256)


def fetch_as(url, name, sha256=None):
    """Download `url` into the cache as `name`, unless it is there."""
    CACHE.mkdir(exist_ok=True)
    dest = CACHE / name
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


def upstream_source():
    """The downloader to bundle, as (repository, commit, release name): the one in UPSTREAM_CONF, else the pinned release."""
    text = UPSTREAM_CONF.read_text(encoding="utf-8-sig") if UPSTREAM_CONF.is_file() else ""
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not lines:
        return UPSTREAM_REPO, UPSTREAM_COMMIT, UPSTREAM_TAG
    found = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/tree/(.+?))?/?", lines[0])
    if len(lines) > 1 or not found:
        sys.exit(f"{UPSTREAM_CONF} needs one address: https://github.com/OWNER/NAME or .../OWNER/NAME/tree/BRANCH")
    repo, ref = found[1], found[2] or "HEAD"
    # Resolved to a commit, because the cache goes by file name: an archive named for a branch would never be refreshed.
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/commits/{quote(ref, safe='')}",
                                 headers={"User-Agent": "gpsync-build", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        commit = json.load(r)["sha"]
    return repo, commit, f"{ref}@{commit[:12]}"


def unpack(archive, into):
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall(into)
    else:
        with tarfile.open(archive) as t:
            t.extractall(into, filter="data")


# ONNX Runtime's license files, from its Python package of the version the separator's ort crate links
# (separator/Cargo.toml).
ONNXRUNTIME_WHEEL = ("https://files.pythonhosted.org/packages/37/de/6cab7e39917cc87728d2f00abe97c81fe86b29f9e1f758627864c28f0c21/"
                     "onnxruntime-1.31.0-cp311-cp311-win_amd64.whl")
ONNXRUNTIME_WHEEL_SHA256 = "317608967b03807ed4661113b08293fac02a1db6496a6863a07d9f19232936ad"
DEMUCS_LICENSE = "https://raw.githubusercontent.com/facebookresearch/demucs/v4.0.1/LICENSE"   # the model's (tools/export_model.py)


def separator_notices(licenses):
    with zipfile.ZipFile(fetch(ONNXRUNTIME_WHEEL, ONNXRUNTIME_WHEEL_SHA256)) as wheel:
        for member, name in (("onnxruntime/LICENSE", "onnxruntime.txt"),
                             ("onnxruntime/ThirdPartyNotices.txt", "onnxruntime-third-party.txt")):
            (licenses / name).write_bytes(wheel.read(member))
    shutil.copy(fetch_as(DEMUCS_LICENSE, "demucs-LICENSE.txt"), licenses / "demucs.txt")


def crate_licenses(triple, dest):
    """The license of every crate in the separator, in one file."""
    meta = json.loads(subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", triple],
        cwd=ROOT / "separator", check=True, capture_output=True, encoding="utf-8").stdout)
    used = {node["id"] for node in meta["resolve"]["nodes"]}
    text = ["The Rust crates in the stem separator, and their licenses.\n"]
    for package in sorted(meta["packages"], key=lambda p: (p["name"], p["version"])):
        if package["id"] not in used or package["name"] == "separator":
            continue
        folder = Path(package["manifest_path"]).parent
        text.append(f"\n{'=' * 100}\n{package['name']} {package['version']}: {package['license'] or 'see below'}\n"
                    f"{package['repository'] or ''}\n")
        for f in sorted(folder.iterdir()):
            if f.is_file() and f.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE", "UNLICENSE")):
                text.append(f"\n--- {f.name} ---\n{f.read_text(encoding='utf-8', errors='replace')}")
    dest.write_text("".join(text), encoding="utf-8")


def vc_runtime(bin_dir, licenses):
    """Put the Visual C++ runtime beside the separator. Windows does not come with it, and an installed one may be older
    than the compiler that built ONNX Runtime."""
    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    found = subprocess.run([str(vswhere), "-latest", "-products", "*", "-version", "[18.0,)", "-requires",
                            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
                           check=True, capture_output=True, text=True).stdout.strip()
    if not found:
        sys.exit("the Visual Studio 2026 C++ build tools are needed")
    folders = (Path(found) / "VC" / "Redist" / "MSVC").glob("*/x64/Microsoft.VC*.CRT")
    numbered = [(tuple(map(int, f.parts[-3].split("."))), f) for f in folders if f.parts[-3].replace(".", "").isdigit()]
    if not numbered:
        sys.exit(f"no Visual C++ runtime under {found}")
    newest = max(numbered)[1]
    for name in VC_RUNTIME:
        shutil.copy(newest / name, bin_dir / name)
    (licenses / "visual-c++-runtime.txt").write_text(
        f"{', '.join(VC_RUNTIME)}\nare the Microsoft Visual C++ Redistributable, copyright Microsoft Corporation, distributed under\n"
        "the Visual Studio license terms: https://visualstudio.microsoft.com/license-terms/\n")


def build_separator(triple, bin_dir, licenses, exe):
    """Build separator/ and put the program, with any libraries it needs beside it, in the runtime."""
    crate = ROOT / "separator"   # cargo reads the crate's .cargo/config.toml from the folder it runs in
    subprocess.run(["cargo", "build", "--release", "--locked"], cwd=crate, check=True)
    built = crate / "target" / "release"
    shutil.copy(built / f"stems{exe}", bin_dir / f"stems{exe}")
    for library in built.glob("*.dll"):
        shutil.copy(library, bin_dir / library.name)   # follows the links ort makes into its download cache
    if exe:
        vc_runtime(bin_dir, licenses)
    shutil.copy(ROOT / "LICENSE", licenses / "tab-sync.txt")
    separator_notices(licenses)
    crate_licenses(triple, licenses / "stems-crates.txt")


def main():
    key = (platform.system(), platform.machine())
    if key not in TARGETS:
        sys.exit(f"no desktop build for {key}")
    triple, python_sha, deno_sha = TARGETS[key]
    windows = key[0] == "Windows"
    exe = ".exe" if windows else ""
    repo, commit, tag = upstream_source()   # before anything is removed: a wrong address stops the build here
    print(f"downloader: {repo} {tag}", flush=True)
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
        archive = fetch(f"https://github.com/{repo}/archive/{commit}.tar.gz")
        unpack(archive, tmp / "up")
        (top,) = (tmp / "up").iterdir()
        shutil.copytree(top, RUNTIME / "upstream", ignore=shutil.ignore_patterns(".github", "tests", "scripts"))
        (RUNTIME / "upstream" / ".release").write_text(tag)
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

    build_separator(triple, bin_dir, licenses, exe)
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    python = RUNTIME / "python" / ("python.exe" if windows else "bin/python3.12")
    subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-compile",
                    "--no-warn-script-location", "-r", str(RUNTIME / "upstream" / "requirements.txt"), NUMPY], check=True)
    shutil.copytree(ROOT / "app", RUNTIME / "app", ignore=shutil.ignore_patterns("__pycache__", "entrypoint.sh", "update.py"))
    for cache in list(RUNTIME.rglob("__pycache__")):
        shutil.rmtree(cache, ignore_errors=True)
    if not windows:  # the bundler follows links and would copy the interpreter once per name
        for link in [p for p in (RUNTIME / "python").rglob("*") if p.is_symlink()]:
            link.unlink()
    print(f"runtime ready in {RUNTIME}")


if __name__ == "__main__":
    main()
