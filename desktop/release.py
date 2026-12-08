#!/usr/bin/env python3
"""What publishing a release of the desktop and Android apps needs, for .github/workflows/alpha.yml. Stdlib only.

    release.py version --channel alpha|beta|stable --run N     print the version to build, or refuse
    release.py manifest --channel C --version V --run N --repo OWNER/NAME --files DIR --out DIR
                                                              gather the build's files in --out and write C.json beside it
    release.py retire C.json                                  mark a downloaded manifest's channel as stopped

The base version (X.Y.Z) is "version" in src-tauri/tauri.conf.json. Alpha and beta builds are X.Y.Z-<channel>.N, a stable
one is X.Y.Z. Installed apps only move to higher versions, so a build must be higher than what its channel, and every more
stable one, already offers: after a beta or a stable release of X.Y.Z, raise the base version before the next alpha.
"""
import argparse
import hashlib
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHANNELS = ("alpha", "beta", "stable")   # in order of stability
MANIFESTS = "https://raw.githubusercontent.com/cgarst/guitar-tab-sync-service/update-manifests"
PLATFORMS = (  # (updater platform, how its package's name ends)
    ("darwin-aarch64", "_aarch64.app.tar.gz"),
    ("windows-x86_64", "-setup.exe"),
)
ANDROID_ENDING = "_android-arm64.apk"


def order(version):
    """A sort key for the versions this script makes, in semantic version order."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta)\.(\d+))?", version)
    if not m:
        raise ValueError(f"not a release version: {version}")
    major, minor, patch, channel, n = m.groups()
    return int(major), int(minor), int(patch), CHANNELS.index(channel or "stable"), int(n or 0)


def new_version(base, channel, run, published):
    """The version to build. `published` maps a channel to the version its manifest offers."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", base):
        raise ValueError(f"the base version must be X.Y.Z, not {base}")
    version = base if channel == "stable" else f"{base}-{channel}.{run}"
    for other in CHANNELS[CHANNELS.index(channel):]:
        if other in published and order(version) <= order(published[other]):
            raise ValueError(f"{version} is not newer than the {other} release {published[other]}; "
                             "raise the version in desktop/src-tauri/tauri.conf.json")
    return version


def local_version(base, published):
    """The version of a build made outside the release workflow: just after the published alpha of the same base, so that
    the installed app is on the alpha channel and moves to the next release."""
    m = re.fullmatch(re.escape(base) + r"-alpha\.(\d+)", published.get("alpha", ""))
    return f"{base}-alpha.{m[1] if m else 0}.local"


def published_versions(base_url=MANIFESTS):
    found = {}
    for channel in CHANNELS:
        try:
            with urllib.request.urlopen(f"{base_url}/{channel}.json", timeout=60) as r:
                found[channel] = json.load(r)["version"]
        except urllib.error.HTTPError as e:
            if e.code != 404:   # anything else must not pass for "never published"
                raise
    return found


def write_manifest(channel, version, run, repo, files, out):
    """Copy the build's files into `out`, named as GitHub will serve them, and write the channel's manifest next to it."""
    out.mkdir(parents=True)
    for f in sorted(files.rglob("*")):
        if f.is_file():
            dest = out / f.name.replace(" ", ".")   # GitHub replaces spaces in asset names
            if dest.exists():
                raise ValueError(f"two files are called {dest.name}")
            shutil.copy(f, dest)
    def url(package):
        return f"https://github.com/{repo}/releases/download/v{version}/{package.name}"

    platforms = {}
    for platform, ending in PLATFORMS:
        packages = [f for f in out.iterdir() if f.name.endswith(ending)]
        if len(packages) != 1 or not Path(f"{packages[0]}.sig").is_file():
            raise ValueError(f"expected one signed package for {platform}, found {[f.name for f in packages]}")
        platforms[platform] = {"url": url(packages[0]), "signature": Path(f"{packages[0]}.sig").read_text().strip()}
    apks = [f for f in out.iterdir() if f.name.endswith(ANDROID_ENDING)]
    if len(apks) != 1:
        raise ValueError(f"expected one Android package, found {[f.name for f in apks]}")
    # Beside "platforms", which the desktop updater insists are all signed its way. Android checks the APK's own signature;
    # the version code is the one the APK was built with (the run number).
    android = {"url": url(apks[0]), "sha256": hashlib.sha256(apks[0].read_bytes()).hexdigest(), "version_code": run}
    manifest = {"version": version, "pub_date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "notes": "",
                "retired": False, "platforms": platforms, "android": android}
    path = out.parent / f"{channel}.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return path


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    v = sub.add_parser("version")
    v.add_argument("--channel", choices=CHANNELS, required=True)
    v.add_argument("--run", type=int, required=True)
    m = sub.add_parser("manifest")
    m.add_argument("--channel", choices=CHANNELS, required=True)
    m.add_argument("--version", required=True)
    m.add_argument("--run", type=int, required=True)
    m.add_argument("--repo", required=True)
    m.add_argument("--files", type=Path, required=True)
    m.add_argument("--out", type=Path, required=True)
    sub.add_parser("retire").add_argument("manifest", type=Path)
    args = ap.parse_args()
    try:
        if args.command == "version":
            base = json.loads((HERE / "src-tauri" / "tauri.conf.json").read_text())["version"]
            print(new_version(base, args.channel, args.run, published_versions()))
        elif args.command == "manifest":
            print(write_manifest(args.channel, args.version, args.run, args.repo, args.files, args.out))
        else:
            data = json.loads(args.manifest.read_text())
            data["retired"] = True
            args.manifest.write_text(json.dumps(data, indent=2) + "\n")
    except ValueError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
