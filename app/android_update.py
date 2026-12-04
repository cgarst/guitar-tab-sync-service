"""The updater of the Android app (android/). It reads the same channel manifests as the desktop app's and picks a release
by the same rules (desktop/src-tauri/src/channels.rs); the app does the installing. The footer's Updates modal drives it
through invoke(), with the desktop app's command names and status. Stdlib only.
"""
import calendar
import copy
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

CHANNELS = ("alpha", "beta", "stable")   # in order of stability
MANIFESTS = "https://raw.githubusercontent.com/cgarst/guitar-tab-sync-service/update-manifests"
CHECK_EVERY = 4 * 60 * 60
STALE_AFTER = 90 * 24 * 60 * 60   # a channel with no release for this long counts as one that may have stopped
CONFIRM = "Confirm the install when Android asks, then open Tab Sync again."


# ---- which release to take ----
def order(version):
    """A sort key in semantic version order."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?", version)
    if not m:
        raise ValueError(f"not a version: {version}")
    pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in (m[4] or "").split(".") if p)
    return int(m[1]), int(m[2]), int(m[3]), not pre, pre


def channel_of(version):
    """The channel a build came from, which a new installation starts on."""
    pre = version.partition("-")[2].split(".")[0]
    return "stable" if not pre else "beta" if pre in ("beta", "rc") else "alpha"


def decide(current, code, chosen, answers, now):
    """`answers` maps each channel to its release, None (nothing there for Android) or an Exception. Returns (channel to
    update from, channel to suggest switching to, latest accepted version). The chosen channel and every more stable one
    are accepted, and the highest version among them wins. Android only installs a build with a higher version code."""
    rank = CHANNELS.index

    def newest(channels):
        found = [(order(answers[c]["version"]), rank(c), c) for c in channels if isinstance(answers.get(c), dict)]
        return max(found)[2] if found else None

    def newer(release):
        return order(release["version"]) > order(current) and release["code"] > code

    accepted, others = CHANNELS[rank(chosen):], CHANNELS[:rank(chosen)]
    best = newest(accepted)
    latest = answers[best]["version"] if best else None
    if best and newer(answers[best]):
        return best, None, latest
    for channel in accepted:   # "up to date" is only true if every accepted channel answered
        if isinstance(answers.get(channel), Exception):
            raise ValueError(f"Could not check the {channel} channel: {answers[channel]}")
    own = answers.get(chosen)
    stopped = own is None or own["retired"] or (own["published"] is not None and now - own["published"] > STALE_AFTER)
    other = newest(others) if stopped else None
    if other and (answers[other]["retired"] or not newer(answers[other])):
        other = None
    return None, other, latest


def parse_manifest(data):
    """The Android release a channel's manifest offers, or None."""
    package = data.get("android")
    if not package:
        return None
    version = data["version"]
    order(version)
    try:
        published = calendar.timegm(time.strptime(data["pub_date"], "%Y-%m-%dT%H:%M:%SZ"))
    except (KeyError, ValueError):
        published = None
    return {"version": version, "code": int(package["version_code"]), "url": package["url"], "sha256": package["sha256"],
            "notes": data.get("notes") or "", "retired": bool(data.get("retired")), "published": published}


def fetch_release(channel):
    try:
        with urllib.request.urlopen(f"{os.environ.get('TABSYNC_UPDATE_BASE') or MANIFESTS}/{channel}.json", timeout=30) as r:
            return parse_manifest(json.load(r))
    except urllib.error.HTTPError as e:
        return None if e.code == 404 else e   # 404: a channel never published
    except Exception as e:
        return e


# ---- the app's updater ----
class Updater:
    def __init__(self, version, code, folder, cache, install, active_jobs):
        """`install(path)` asks Android to install the package; what comes of it is reported to result()."""
        self.code, self.settings_file, self.cache = code, Path(folder) / "updates.json", Path(cache) / "updates"
        self._install, self._active_jobs = install, active_jobs
        self._lock = threading.RLock()
        self._found = None
        shutil.rmtree(self.cache, ignore_errors=True)   # a package from before this start, such as the one now installed
        try:
            saved = json.loads(self.settings_file.read_text())
        except (OSError, ValueError):
            saved = {}
        channel = saved.get("channel")
        self._status = {"version": version, "channel": channel if channel in CHANNELS else channel_of(version),
                        "automatic": saved.get("automatic", True) is not False, "phase": "idle", "percent": None,
                        "checked": False, "update": None, "switch_to": None, "latest": None, "busy": 0, "error": None,
                        "note": None}

    def status(self):
        with self._lock:
            return copy.deepcopy(self._status)

    def run(self):
        while True:
            if self.status()["automatic"]:
                self.check()
            time.sleep(CHECK_EVERY)

    def _begin(self, phase):
        with self._lock:
            if self._status["phase"] != "idle":
                return False
            self._status.update(phase=phase, percent=None, error=None, note=None)
            return True

    def _background(self, target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    def check(self):
        """Start a check, unless one or an install is under way."""
        if self._begin("checking"):
            self._background(self._check)

    def _check(self):
        with self._lock:
            current, chosen = self._status["version"], self._status["channel"]
        answers = {channel: fetch_release(channel) for channel in CHANNELS}
        try:
            update, switch_to, latest = decide(current, self.code, chosen, answers, time.time())
        except ValueError as e:   # what an earlier check found stays on offer
            return self._idle(checked=True, busy=0, error=str(e))

        def offer(channel):
            return channel and {"version": answers[channel]["version"], "channel": channel, "notes": answers[channel]["notes"]}

        with self._lock:
            self._found = answers[update] if update else None
            self._idle(checked=True, busy=0, update=offer(update), switch_to=offer(switch_to), latest=latest)

    def _idle(self, **changes):
        with self._lock:
            self._status.update(changes, phase="idle")

    def settings(self, channel, automatic):
        if channel not in CHANNELS:
            raise ValueError("There is no such channel.")
        with self._lock:
            if self._status["phase"] != "idle":
                raise ValueError("An update check or install is under way.")
            self.settings_file.parent.mkdir(parents=True, exist_ok=True)
            self.settings_file.write_text(json.dumps({"channel": channel, "automatic": bool(automatic)}))
            if channel != self._status["channel"]:   # what was found was for the old channel
                self._found = None
                self._status.update(checked=False, update=None, switch_to=None, latest=None, busy=0)
            self._status.update(channel=channel, automatic=bool(automatic))
            unchecked = not self._status["checked"]
        if unchecked:
            self.check()

    def install(self, force):
        """Download the update and have it installed. Unless `force`, stop short while jobs are running."""
        with self._lock:
            release = self._found
            if release and self._begin("downloading"):
                self._background(self._download_and_install, release, force)

    def _held_back(self, force):
        busy = 0 if force else self._active_jobs()
        if busy:
            self._idle(busy=busy)
        return busy

    def _download_and_install(self, release, force):
        try:
            package = self.cache / f"{release['sha256']}.apk"
            if not package.is_file():
                if self._held_back(force):
                    return
                self._download(release, package)
            if self._held_back(force):   # a job may have started during the download
                return
            with self._lock:
                self._status.update(phase="installing", busy=0)
            self._install(str(package))
        except Exception as e:
            self._idle(error=f"Could not install the update: {e}")

    def _download(self, release, package):
        self.cache.mkdir(parents=True, exist_ok=True)
        for old in self.cache.iterdir():
            old.unlink()
        part, digest, got = package.with_suffix(".part"), hashlib.sha256(), 0
        with urllib.request.urlopen(release["url"], timeout=30) as r, open(part, "wb") as out:
            total = int(r.headers.get("Content-Length") or 0)
            while chunk := r.read(1 << 18):
                out.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                if total:
                    with self._lock:
                        self._status["percent"] = min(100, got * 100 // total)
        if digest.hexdigest() != release["sha256"]:
            part.unlink()
            raise ValueError("the download is damaged; try again")
        part.rename(package)

    def result(self, outcome, why):
        """What the app heard from Android: "confirm" (it is asking the user), "cancelled" or "failed"."""
        if outcome == "confirm":
            self._idle(note=CONFIRM)
        else:
            self._idle(note=None, error=f"Could not install the update: {why}" if outcome == "failed" else None)


_updater = None


def start(host, version, code):
    """Begin checking for updates. `host` is the app: host.install(path) asks Android to install a package."""
    global _updater
    import gpsync
    _updater = Updater(version, code, gpsync.DATA, os.environ["TMPDIR"], host.install, gpsync.active_work)
    threading.Thread(target=_updater.run, daemon=True).start()


def result(outcome, why):
    if _updater:
        _updater.result(outcome, why)


def invoke(command, arguments):
    """A command from the page, with its arguments as JSON. Returns the status, or {"failure": why}, as JSON."""
    try:
        args = json.loads(arguments)
        if command == "update_settings":
            _updater.settings(args["channel"], args["automatic"])
        elif command == "update_check":
            _updater.check()
        elif command == "update_install":
            _updater.install(args["force"])
        elif command != "update_status":
            raise ValueError(f"no such command: {command}")
        return json.dumps(_updater.status())
    except Exception as e:
        return json.dumps({"failure": str(e)})
