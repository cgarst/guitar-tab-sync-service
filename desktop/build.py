#!/usr/bin/env python3
"""Build the installer from the assembled runtime: `python3 desktop/build.py [--version X.Y.Z]`.

Without --version the build is X.Y.Z-alpha.N.local, where X.Y.Z is the version in src-tauri/tauri.conf.json and N is the
latest published alpha's number, so the installed app updates to the next release.

With an updater signing key (TAURI_SIGNING_PRIVATE_KEY or TAURI_SIGNING_PRIVATE_KEY_PATH, and
TAURI_SIGNING_PRIVATE_KEY_PASSWORD, in the environment or desktop/.env) the build also makes what installed apps update
from: on macOS an .app.tar.gz, on Windows the installer itself, each with a .sig.

Windows: an NSIS installer (unsigned). macOS: a .dmg, signed with a Developer ID and notarized when the settings below are
there (environment, or desktop/.env, which is git-ignored); otherwise ad-hoc signed.

    MACOS_DEVELOPER_ID_IDENTITY (or APPLE_SIGNING_IDENTITY)   "Developer ID Application: Name (TEAMID)", in a keychain
    ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_PATH                    App Store Connect API key, for notarization

Every program in the bundled runtime is signed here first: the bundler signs only the app itself, and Apple rejects a
bundle with any unsigned code in it.
"""
import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import release

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "src-tauri" / "runtime"
BUNDLE = HERE / "src-tauri" / "target" / "release" / "bundle"
MACH_O = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xce\xfa\xed\xfe"}


def load_env():
    path = HERE / ".env"
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def mach_o_files():
    for p in sorted(RUNTIME.rglob("*")):
        if p.is_file() and not p.is_symlink():
            with open(p, "rb") as f:
                if f.read(4) in MACH_O:
                    yield p


def sign_runtime(identity):
    files = list(mach_o_files())
    print(f"signing {len(files)} programs and libraries in the runtime", flush=True)
    for p in files:
        cmd = ["codesign", "--force", "--options", "runtime", "--timestamp", "--sign", identity]
        if p.name == "deno":
            cmd += ["--entitlements", str(HERE / "entitlements-deno.plist")]
        elif p.name.startswith("python3"):
            cmd += ["--entitlements", str(HERE / "entitlements-python.plist")]
        subprocess.run([*cmd, str(p)], check=True, capture_output=True)


def local_version():
    base = json.loads((HERE / "src-tauri" / "tauri.conf.json").read_text())["version"]
    try:
        published = release.published_versions()
    except (OSError, ValueError) as e:
        print(f"WARNING: could not read the published versions ({e}), so the app will offer the latest alpha", flush=True)
        published = {}
    return release.local_version(base, published)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version")
    args = ap.parse_args()
    if not (RUNTIME / "app" / "server.py").is_file():
        sys.exit("run desktop/fetch_runtime.py first")
    mac = platform.system() == "Darwin"
    load_env()
    config, env, notarize = {"bundle": {}}, dict(os.environ), None
    version = config["version"] = args.version or local_version()
    print(f"building version {version}", flush=True)
    key_file = env.pop("TAURI_SIGNING_PRIVATE_KEY_PATH", "")
    if key_file and not env.get("TAURI_SIGNING_PRIVATE_KEY"):
        env["TAURI_SIGNING_PRIVATE_KEY"] = Path(key_file).expanduser().read_text().strip()
    updatable = bool(env.get("TAURI_SIGNING_PRIVATE_KEY"))
    if updatable:
        env.setdefault("TAURI_SIGNING_PRIVATE_KEY_PASSWORD", "")   # unset, the CLI stops to ask
        config["bundle"]["createUpdaterArtifacts"] = True
    else:
        env.pop("TAURI_SIGNING_PRIVATE_KEY", None)
        print("WARNING: no updater signing key, so this build makes nothing to update from", flush=True)
    if mac:
        identity = env.get("MACOS_DEVELOPER_ID_IDENTITY") or env.get("APPLE_SIGNING_IDENTITY")
        for name in ("APPLE_SIGNING_IDENTITY", "APPLE_CERTIFICATE", "APPLE_ID", "APPLE_API_KEY", "APPLE_API_ISSUER", "APPLE_API_KEY_PATH"):
            env.pop(name, None)
        if identity and identity != "-":
            sign_runtime(identity)
            env["APPLE_SIGNING_IDENTITY"] = identity
            config["bundle"]["macOS"] = {"signingIdentity": identity}
            key_id, issuer, key = (os.environ.get(n) or os.environ.get(alt) for n, alt in (
                ("ASC_KEY_ID", "APPLE_API_KEY"), ("ASC_ISSUER_ID", "APPLE_API_ISSUER"), ("ASC_KEY_PATH", "APPLE_API_KEY_PATH")))
            if key_id and issuer and key:
                env.update(APPLE_API_KEY=key_id, APPLE_API_ISSUER=issuer, APPLE_API_KEY_PATH=key)
                notarize = ["--key", key, "--key-id", key_id, "--issuer", issuer]
            else:
                print("WARNING: no App Store Connect API key, so the build is signed but not notarized", flush=True)
        else:
            print("WARNING: no Developer ID identity, so the build is only ad-hoc signed", flush=True)
    if mac:
        # Skips the step of the disk image script that arranges its window through Finder. With Finder looking at the
        # volume, unmounting it can fail ("Resource busy"), and the build with it.
        env["CI"] = "true"
    shutil.rmtree(BUNDLE, ignore_errors=True)
    npx = shutil.which("npx") or sys.exit("npx was not found")
    bundles = ("app,dmg" if updatable else "dmg") if mac else "nsis"
    subprocess.run([npx, "tauri", "build", "--bundles", bundles, "--config", json.dumps(config)],
                   cwd=HERE, env=env, check=True)
    (installer,) = BUNDLE.glob("dmg/*.dmg" if mac else "nsis/*.exe")
    if notarize:   # the bundler notarized the app; the disk image needs its own ticket
        subprocess.run(["xcrun", "notarytool", "submit", str(installer), "--wait", *notarize], check=True)
        subprocess.run(["xcrun", "stapler", "staple", str(installer)], check=True)
        subprocess.run(["spctl", "-a", "-vv", "-t", "open", "--context", "context:primary-signature", str(installer)], check=True)
    if mac and updatable:   # the package's own name says neither the version nor the processor
        (package,) = BUNDLE.glob("macos/*.app.tar.gz")
        named = package.with_name(f"{package.name.removesuffix('.app.tar.gz')}_{version}_aarch64.app.tar.gz")
        Path(f"{package}.sig").rename(f"{named}.sig")
        package.rename(named)
    print(f"built {installer}")


if __name__ == "__main__":
    main()
