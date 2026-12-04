"""The desktop app's own copy of StemDeck: install it, run it, find its port, quit it, remove it.

Everything lives in $GPSYNC_STEMDECK_DIR (unset outside the desktop app, which turns all of this off):

    app/             the released StemDeck desktop app, as downloaded
    data/            its whole data folder (STEMDECK_DATA_DIR): runtime, models, settings, songs
    installed.json   written when the install finished
    process.json     the StemDeck we launched, so a later start of this app finds it again

A StemDeck the user installed themselves is found where it usually is (or at $GPSYNC_STEMDECK_APP), offered to be opened, and
never changed or removed. StemDeck is a separate AGPL-3.0 program: it is downloaded from
its own releases when the user asks, and only talked to over HTTP.

The port: a free one is written into our copy's settings.json before each launch. StemDeck moves to another one if that
was taken in the meantime, so the address is read back from the line its backend logs once it listens.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import platform_compat

VERSION = "0.21.0"
RELEASES = f"https://github.com/stemdeckapp/stemdeck/releases/download/v{VERSION}/"
PACKAGES = {  # (system, machine) -> (file, SHA-256)
    ("Darwin", "arm64"): ("StemDeck-macOS-arm64.dmg", "8d1e8efcfdc9506a169cc4176ff6f1a62ac589d76531bbc236b5d2acbfec9956"),
    ("Darwin", "x86_64"): ("StemDeck-macOS-x64.dmg", "ef1d7a39aa26e60d609e8f2ea09b3b5aeadbfa3fc4a2b653381cd20e4cdd88de"),
    ("Windows", "AMD64"): ("StemDeck-Windows-x64.zip", "7e330cc01a15101653e11a115758ef4b532cd6a8085e68799ad16e7afe312d1b"),
}
# Windows has two packages. The plain one never uses a GPU; the NVIDIA one installs CUDA support during its first run.
NVIDIA_PACKAGE = ("StemDeck-Windows-x64.NVIDIA.zip", "a393bf7deb1dcec6e3e96c0308263bf3fce02f302dd7c4a1247be49850ec4cfd")
NEEDED_BYTES = 4 * 1024 ** 3          # free space asked for: the app, its runtime and its models, with room for songs
NVIDIA_NEEDED_BYTES = 10 * 1024 ** 3  # CUDA support is several GB more
LISTENING = re.compile(r"Uvicorn running on http://[^:\s]+:(\d+)")


class ManagerError(Exception):
    pass


def base():
    value = os.environ.get("GPSYNC_STEMDECK_DIR", "").strip()
    return Path(value) if value else None


def _nvidia_smi():
    """Where nvidia-smi may be, as StemDeck itself looks: System32, the PATH, then the driver store."""
    root = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    yield from (p for p in [root / "nvidia-smi.exe"] if p.is_file())
    if found := shutil.which("nvidia-smi"):
        yield Path(found)
    yield from root.glob("DriverStore/FileRepository/nv*/nvidia-smi.exe")


_gpu = None   # asked once: nvidia-smi can take seconds on a laptop that has the GPU asleep


def has_nvidia_gpu():
    """True on Windows when nvidia-smi names a GPU."""
    global _gpu
    if _gpu is None:
        _gpu = False
        if platform_compat.WINDOWS:
            for smi in _nvidia_smi():
                try:
                    r = subprocess.run([str(smi), "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                                       text=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if r.returncode == 0 and r.stdout.strip():
                    _gpu = True
                    break
    return _gpu


def variant():
    """Which package suits this computer: "nvidia" or "standard"."""
    return "nvidia" if platform.system() == "Windows" and has_nvidia_gpu() else "standard"


def package():
    """(URL, SHA-256) for this computer, or None when StemDeck has no build for it."""
    found = PACKAGES.get((platform.system(), platform.machine()))
    if found and variant() == "nvidia":
        found = NVIDIA_PACKAGE
    return (RELEASES + found[0], found[1]) if found else None


def needed_bytes():
    return NVIDIA_NEEDED_BYTES if variant() == "nvidia" else NEEDED_BYTES


def enabled():
    return base() is not None and (platform.system(), platform.machine()) in PACKAGES


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def installed_version():
    return _read(base() / "installed.json").get("version") if base() else None


def command():
    """The program of our installed copy."""
    app = base() / "app"
    if platform_compat.WINDOWS:
        return [str(app / "StemDeck.exe")]
    return [str(app / "StemDeck.app" / "Contents" / "MacOS" / "stemdeck")]


# --------------------------------------------------------------------------- #
# The process
# --------------------------------------------------------------------------- #
def _identity(pid):
    """Something that stays the same for as long as this process lives and differs for a later one with the same number;
    None when there is no such process."""
    if platform_compat.WINDOWS:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        handle = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            times = [wintypes.FILETIME() for _ in range(4)]
            if not k.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
                return None
            if not k.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times]):
                return None
            return f"{times[0].dwHighDateTime}.{times[0].dwLowDateTime}"
        finally:
            k.CloseHandle(wintypes.HANDLE(handle))
    r = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat=,lstart="], capture_output=True, text=True,
                       env={"LC_ALL": "C"})
    state, _, started = r.stdout.strip().partition(" ")
    return None if r.returncode or state.startswith("Z") else started.strip()


def _pid():
    """The process number of the StemDeck we launched, while it lives."""
    saved = _read(base() / "process.json")
    pid = saved.get("pid")
    if not isinstance(pid, int) or _identity(pid) != saved.get("identity"):
        return None
    return pid


def _logged_url(data=None):
    try:
        text = ((data or base() / "data") / "logs" / "backend.log").read_text(errors="replace")
    except OSError:
        return ""
    ports = LISTENING.findall(text)
    return f"http://127.0.0.1:{ports[-1]}" if ports else ""


_cache = (0.0, None, None)   # (time, folder, status), so a page listing many jobs asks once
_lock = threading.RLock()


def _probe():
    """(state, url, version) of the installed copy: stopped, starting (launched, not answering yet) or running."""
    global _cache
    when, folder, value = _cache
    if folder == base() and time.monotonic() - when < 2:
        return value
    value = ("stopped", "", "")
    if installed_version() and _pid():
        value = ("starting", "", "")
        url = _logged_url()
        if url:
            from stemdeck import StemDeck, StemDeckError
            try:
                value = ("running", url, StemDeck(url).health(timeout=2)["version"])
            except StemDeckError:
                pass
    _cache = (time.monotonic(), base(), value)
    return value


def _forget():
    global _cache, _external_cache
    _cache = (0.0, None, None)
    _external_cache = (0.0, None, ("", ""))


def url():
    """Where our copy, or else the user's own StemDeck, answers right now; "" when neither is known to."""
    if not enabled():
        return ""
    return _probe()[1] or _probe_external()[0]


# --------------------------------------------------------------------------- #
# A StemDeck the user installed themselves
# --------------------------------------------------------------------------- #
def external_app():
    """The user's own StemDeck (the .app on macOS, StemDeck.exe on Windows), or None."""
    chosen = os.environ.get("GPSYNC_STEMDECK_APP", "").strip()
    home = Path.home()
    if platform_compat.WINDOWS:
        # The Windows download is a folder the user unzips wherever they like; these are the likely places.
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        found = [Path(chosen)] if chosen else []
        found.append(Path("C:/StemDeck/StemDeck.exe"))
        found.append(local / "Programs" / "StemDeck" / "StemDeck.exe")
        for folder in (home / "Downloads", home / "Desktop", home):
            found += sorted(folder.glob("StemDeck*/StemDeck.exe"), reverse=True)
            found += sorted(folder.glob("StemDeck*/StemDeck*/StemDeck.exe"), reverse=True)
        return next((p for p in found if p.is_file()), None)
    found = [Path(chosen)] if chosen else []
    found += [Path("/Applications/StemDeck.app"), home / "Applications" / "StemDeck.app"]
    return next((p for p in found if (p / "Contents" / "MacOS").is_dir()), None)


def _external_data(app):
    """Where that StemDeck keeps its data, and so its backend log."""
    if platform_compat.WINDOWS:
        if (app.parent / "portable.txt").is_file():
            return app.parent / "data"
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "StemDeck"
    return Path.home() / "Library" / "Application Support" / "StemDeck"


_external_cache = (0.0, None, ("", ""))   # (time, app, (url, version))


def _probe_external():
    """(url, version) of the user's own StemDeck while it answers, else ("", ""). Read only: nothing of it is changed."""
    global _external_cache
    app = external_app()
    when, seen, value = _external_cache
    if seen == app and time.monotonic() - when < 2:
        return value
    value = ("", "")
    link = _logged_url(_external_data(app)) if app else ""
    if link:
        from stemdeck import StemDeck, StemDeckError
        try:
            value = (link, StemDeck(link).health(timeout=2)["version"])
        except StemDeckError:
            pass
    _external_cache = (time.monotonic(), app, value)
    return value


def open_external():
    """Open the user's own StemDeck, and put it out of view once it answers."""
    app = external_app()
    if not app:
        raise ManagerError("StemDeck was not found on this computer")
    try:
        if platform_compat.WINDOWS:
            subprocess.Popen([str(app)], cwd=app.parent, env=_clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=0x00000200)
        else:   # `open` brings it forward when it already runs
            subprocess.run(["/usr/bin/open", str(app)], check=True, capture_output=True, env=_clean_env(), timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise ManagerError(f"StemDeck could not be opened: {e}") from e
    _forget()
    _tuck_when_ready(lambda: _external_pids(app), lambda: bool(_probe_external()[0]), early=False, limit=600)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _clean_env():
    """The environment StemDeck is started with: the user's, without this app's own settings, token and bundled tools."""
    ours = ("GPSYNC_", "STEMDECK_", "PYTHON", "UPSTREAM_")
    drop = {"AUTH_TOKEN", "DATA_DIR", "HOST", "PORT", "PUBLIC_BASE_URL", "YOUTUBE_PROXY_URL", "OPEN_LINK_TEMPLATE",
            "OPEN_LINK_LABEL", "FILE_TTL_MINUTES", "JOB_TTL_MINUTES"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in drop and not k.upper().startswith(ours)}
    bundled = os.environ.get("GPSYNC_BIN_DIR", "")
    if bundled:
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != bundled)
    return env


def start():
    """Launch our copy, unless it already runs. Its window opens; on the first run it finishes its own setup there."""
    with _lock:
        if not installed_version():
            raise ManagerError("StemDeck is not installed")
        if _pid():
            return
        data = base() / "data"
        jobs = data / "jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        settings = _read(data / "settings.json")
        # Loopback only. `jobs_dir` keeps its songs in our folder, away from a library of the user's own StemDeck.
        settings.update(port=_free_port(), allow_network=False, jobs_dir=str(jobs))
        (data / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        (data / "logs" / "backend.log").unlink(missing_ok=True)   # so an old address is not read as the new one
        env = {**_clean_env(), "STEMDECK_DATA_DIR": str(data), "STEMDECK_JOBS_DIR": str(jobs)}
        flags = 0x00000200 if platform_compat.WINDOWS else 0   # CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(command(), cwd=base(), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True, creationflags=flags)
        except OSError as e:
            raise ManagerError(f"StemDeck could not be started: {e}") from e
        threading.Thread(target=proc.wait, daemon=True).start()
        (base() / "process.json").write_text(json.dumps({"pid": proc.pid, "identity": _identity(proc.pid)}))
        _forget()
        _tuck_when_ready(lambda: [p for p in [_pid()] if p], lambda: _probe()[0] == "running",
                         early=bool(_read(base() / "installed.json").get("set_up")), on_ready=_set_up)


def stop():
    """Quit the StemDeck we launched, with its backend."""
    global _watch
    _watch += 1
    with _lock:
        pid = _pid() if base() else None
        if pid:
            if platform_compat.WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
            else:
                for sig, seconds in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
                    try:
                        os.killpg(pid, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                    end = time.monotonic() + seconds
                    while time.monotonic() < end and _group_alive(pid):
                        time.sleep(0.2)
                    if not _group_alive(pid):
                        break
            end = time.monotonic() + 10
            while _pid():
                if time.monotonic() > end:
                    raise ManagerError("StemDeck did not quit; close its window and try again")
                time.sleep(0.2)
        if base():
            (base() / "process.json").unlink(missing_ok=True)
        _forget()


def _group_alive(pgid):
    r = subprocess.run(["/bin/ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True)
    return any(f[0] == str(pgid) and not f[1].startswith("Z") for f in (l.split() for l in r.stdout.splitlines()) if len(f) == 2)


# --------------------------------------------------------------------------- #
# The window: seen while StemDeck sets up, out of the way afterwards
# --------------------------------------------------------------------------- #
# macOS: hide the application (as Cmd+H does). NSRunningApplication needs no accessibility or automation permission.
MAC_WINDOW = """function run(argv){ObjC.import('AppKit');var a=$.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[0]));
if(a.isNil())return 'gone';if(argv[1]==='hide'){a.hide}else{a.unhide;a.activateWithOptions(3)}return 'ok'}"""


def set_window(pid, show):
    """Bring a program's window up, or put it out of view: hidden on macOS, minimized on Windows (so it stays in the taskbar)."""
    if not platform_compat.WINDOWS:
        try:
            subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", MAC_WINDOW, str(pid), "show" if show else "hide"],
                           capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL("user32")

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(window, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(window) and user.GetWindowTextLengthW(window):
            if not show:
                user.ShowWindowAsync(window, 7)   # SW_SHOWMINNOACTIVE: minimize without taking the focus
            else:
                if user.IsIconic(window):
                    user.ShowWindowAsync(window, 9)   # SW_RESTORE
                user.SetForegroundWindow(window)
        return True

    user.EnumWindows(each, 0)


def _external_pids(app):
    """The processes of the user's own StemDeck."""
    if platform_compat.WINDOWS:
        script = "Get-Process StemDeck -ErrorAction SilentlyContinue | ForEach-Object { \"$($_.Id)|$($_.Path)\" }"
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=30)
        rows = (line.split("|", 1) for line in r.stdout.splitlines() if "|" in line)
        return [int(pid) for pid, path in rows if os.path.normcase(path.strip()) == os.path.normcase(str(app))]
    r = subprocess.run(["/bin/ps", "-A", "-o", "pid=,command="], capture_output=True, text=True)
    program = str(app / "Contents" / "MacOS") + "/"
    rows = (line.strip().partition(" ") for line in r.stdout.splitlines())
    return [int(pid) for pid, _, command in rows if command.strip().startswith(program)]


_watch = 0   # raised to make an earlier watcher let go: the user asked to see the window, or quit StemDeck


def _tuck_when_ready(pids, ready, early, limit=3600, patience=90, settle=(1.5, 3.0), on_ready=None):
    """Put StemDeck out of view once it answers. `early` (it has set up before): hide it from the start, and bring it back
    if it has not answered after `patience` seconds, because then it is waiting for the user."""
    global _watch
    _watch += 1
    mine = _watch

    def hide():
        for pid in pids():
            set_window(pid, False)

    def run():
        started = time.monotonic()
        while mine == _watch:
            _forget()
            if ready():
                if on_ready:
                    on_ready()
                for pause in settle:   # its window turns from the setup screen into the app just after it answers
                    time.sleep(pause)
                    if mine == _watch:
                        hide()
                return
            waited = time.monotonic() - started
            if waited > limit or (waited > 15 and not pids()):
                return
            if early:
                if waited > patience:
                    for pid in pids():
                        set_window(pid, True)
                    return
                hide()
            time.sleep(0.7)

    threading.Thread(target=run, daemon=True).start()


def _set_up():
    """Remember that our copy has finished its first setup, so later starts can be out of view from the beginning."""
    saved = _read(base() / "installed.json")
    if saved and not saved.get("set_up"):
        (base() / "installed.json").write_text(json.dumps({**saved, "set_up": True}))


def show():
    """Bring StemDeck's window up: our copy when it runs, else the user's own."""
    global _watch
    _watch += 1
    ours = _pid() if installed_version() else None
    app = external_app()
    pids = [ours] if ours else _external_pids(app) if app else []
    if not pids:
        raise ManagerError("StemDeck is not running")
    for pid in pids:
        set_window(pid, True)


# --------------------------------------------------------------------------- #
# Install and uninstall
# --------------------------------------------------------------------------- #
class _Cancelled(Exception):
    pass


_install = None   # {"message", "percent", "cancel": Event, "thread"} while an install runs
_error = ""       # why the last action failed


def _download(link, sha256, dest, job):
    digest = hashlib.sha256()
    req = urllib.request.Request(link, headers={"User-Agent": "gpsync-service"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while chunk := r.read(1 << 18):
            if job["cancel"].is_set():
                raise _Cancelled()
            f.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            job["percent"] = done * 100 // total if total else None
    if digest.hexdigest() != sha256:
        raise ManagerError("The StemDeck download is damaged or was changed (checksum mismatch). Nothing was installed.")


def _unpack(archive, into):
    """The released archive -> the folder that becomes app/."""
    into.mkdir(parents=True)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                info.filename = info.filename.replace("\\", "/")   # the release is zipped with Windows separators
                z.extract(info, into)
        return
    mount = archive.parent / "mount"
    mount.mkdir(exist_ok=True)
    subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount), str(archive)],
                   check=True, capture_output=True, timeout=120)
    try:
        subprocess.run(["/usr/bin/ditto", str(mount / "StemDeck.app"), str(into / "StemDeck.app")], check=True,
                       capture_output=True, timeout=300)
    finally:
        subprocess.run(["/usr/bin/hdiutil", "detach", str(mount), "-force"], capture_output=True, timeout=60)


def _run_install(job):
    global _install, _error
    work = base() / "download"
    try:
        kind = variant()
        link, sha256 = package()
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        archive = work / link.rsplit("/", 1)[-1]
        job["message"] = "Downloading StemDeck (NVIDIA version)" if kind == "nvidia" else "Downloading StemDeck"
        _download(link, sha256, archive, job)
        job.update(message="Unpacking StemDeck", percent=None)
        _unpack(archive, work / "app")
        if job["cancel"].is_set():
            raise _Cancelled()
        shutil.rmtree(base() / "app", ignore_errors=True)
        os.replace(work / "app", base() / "app")
        (base() / "installed.json").write_text(json.dumps({"version": VERSION, "variant": kind}))
        job["message"] = "Starting StemDeck"
        start()
    except _Cancelled:
        pass
    except subprocess.CalledProcessError as e:
        _error = f"StemDeck could not be unpacked: {(e.stderr or b'').decode(errors='replace').strip() or e}"
    except Exception as e:
        _error = str(e) if isinstance(e, ManagerError) else f"StemDeck could not be installed: {e}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _install = None
        _forget()


def install():
    """Download, check and unpack StemDeck in the background, then start it. Also replaces an older version, keeping data/."""
    global _install, _error
    with _lock:
        if _install:
            return
        if not enabled():
            raise ManagerError("StemDeck cannot be installed on this computer")
        base().mkdir(parents=True, exist_ok=True)
        free, needed = shutil.disk_usage(base()).free, needed_bytes()
        if free < needed:
            raise ManagerError(f"StemDeck needs about {needed >> 30} GB of free disk space; {free / 1024 ** 3:.1f} GB is free")
        stop()
        _error = ""
        _install = {"message": "Starting the download", "percent": None, "cancel": threading.Event()}
        _install["thread"] = threading.Thread(target=_run_install, args=(_install,), daemon=True)
        _install["thread"].start()


def uninstall():
    """Quit and delete our copy with all its data. Also cancels an install that is running."""
    job = _install
    if job:
        job["cancel"].set()
        job["thread"].join(timeout=90)
        if job["thread"].is_alive():
            raise ManagerError("The install is still finishing; try again in a minute")
    with _lock:
        if not base():
            return
        stop()
        (base() / "installed.json").unlink(missing_ok=True)
        for attempt in range(20):   # Windows lets go of a quit program's files a moment later
            shutil.rmtree(base(), ignore_errors=True)
            if not base().exists():
                break
            time.sleep(0.5)
        _forget()
        if base().exists():
            raise ManagerError(f"Some StemDeck files could not be deleted: {base()}")


def act(action):
    """Run a button's action; a failure is kept for the page to show."""
    global _error
    actions = {"install": install, "start": start, "stop": stop, "uninstall": uninstall, "open": open_external, "show": show}
    if action not in actions:
        return False
    _error = ""
    try:
        actions[action]()
    except (ManagerError, OSError) as e:
        _error = str(e)
    return True


def status():
    """{state: absent|external|installing|stopped|starting|running, message, percent, url, version, installed, outdated, add_gpu,
    error}. `external`: we installed none, but the user has their own StemDeck (url and version are set while it answers).
    `add_gpu`: the standard Windows package is installed on a computer that has an NVIDIA GPU."""
    job = _install
    version = installed_version()
    s = {"state": "absent", "message": "", "percent": None, "url": "", "version": "", "installed": version,
         "outdated": bool(version) and version != VERSION,
         "add_gpu": bool(version) and _read(base() / "installed.json").get("variant") == "standard" and variant() == "nvidia",
         "error": _error}
    if job:
        s.update(state="installing", message=job["message"], percent=job["percent"])
    elif version:
        state, link, running = _probe()
        s.update(state=state, url=link, version=running or version)
    elif external_app():
        link, running = _probe_external()
        s.update(state="external", url=link, version=running)
    return s
