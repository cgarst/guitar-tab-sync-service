"""The stem separator: separator/'s `stems` program, which runs htdemucs_6s on ONNX Runtime (stdlib only here).

    STEMS_ENABLED=0       make no stems
    STEMS_DEVICE=cpu      do not use the GPU (the default, auto, uses it where the build has one)
    STEMS_THREADS=N       CPU threads (default: the separator's choice)
    STEMS_BIN             the program (default: `stems` on PATH)
    STEMS_LIB             the separator as a library, used instead of the program (Android)
    STEMS_MODEL_DIR       where the model is downloaded to (default: $DATA_DIR/models)
"""
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# The separator these outputs come from. It is the crate's version (separator/Cargo.toml; a test checks it), so that
# changing the separator changes this file, and with it gpsync.code_version.
STEMS_VERSION = "1.0.0"

# The full htdemucs_6s set, in the order the pack lists them.
ALL_STEMS = ("vocals", "drums", "bass", "guitar", "piano", "other")

LOSSLESS_EXTS = {"wav", "flac"}
USAGE_FAILURE, ORDINARY_FAILURE = 2, 1   # any other exit code means the model could not run, or the program crashed
TEMPORARY = ".stems-tmp"   # the separator's working folder (separator/src/lib.rs)
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


class StemsError(Exception):
    pass


def mix_format_for(filename):
    """Lossless source -> flac, lossy -> mp3 (so a stem is about the size of the source)."""
    ext = Path(filename).suffix.lower().lstrip(".")
    return "flac" if ext in LOSSLESS_EXTS else "mp3"


def enabled():
    return os.environ.get("STEMS_ENABLED", "1").strip() != "0"


def program():
    """The separator's path, or None when there is none."""
    configured = os.environ.get("STEMS_BIN", "").strip()
    if configured:
        return configured if os.path.isfile(configured) else None
    return shutil.which("stems")


def library():
    """The path of the separator as a library (separator/src/ffi.rs), or None."""
    configured = os.environ.get("STEMS_LIB", "").strip()
    return configured if configured and os.path.isfile(configured) else None


def available():
    """Whether this installation can make stems."""
    return enabled() and (library() or program()) is not None


def _command(*args):
    path = program()
    if not path:
        raise StemsError("The stem separator is not installed.")
    # A Python script stands in for the program in the tests, and Windows cannot start one by itself.
    return [sys.executable, path, *args] if path.endswith(".py") else [path, *args]


def check():
    """What the separator says it is: {"version", "devices"}. Raises StemsError when stems cannot be made."""
    if not enabled():
        raise StemsError("Stems are turned off.")
    if library():
        _load()
        return {"version": STEMS_VERSION, "devices": ["cpu"]}
    try:
        r = subprocess.run(_command("probe"), capture_output=True, text=True, timeout=60)
        info = json.loads(r.stdout)
        if r.returncode or not info["devices"]:
            raise ValueError(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        raise StemsError(f"The stem separator does not start: {e}") from e
    return info


def model_dir():
    configured = os.environ.get("STEMS_MODEL_DIR", "").strip()
    return Path(configured or Path(os.environ.get("DATA_DIR", "/data")) / "models").resolve()


def environment(environ=None):
    """The separator's environment. The model comes from GitHub, so the proxy that is there for YouTube is left out."""
    env = dict(os.environ if environ is None else environ)
    proxy = env.get("YOUTUBE_PROXY_URL", "").strip()
    if proxy:
        for name in PROXY_VARS:
            if env.get(name) == proxy:
                del env[name]
    return env


def remove_temporary(folder):
    """Remove the separator's working files from the folder it was writing to."""
    shutil.rmtree(Path(folder) / TEMPORARY, ignore_errors=True)


def _run(args, deadline):
    """Run the separator and show its lines. Returns (exit code, last line)."""
    try:
        child = subprocess.Popen(_command(*args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, errors="replace", env=environment())
    except OSError as e:
        raise StemsError(f"The stem separator does not start: {e}") from e
    late = threading.Event()

    def give_up():
        late.set()
        child.kill()

    timer = threading.Timer(max(1, deadline - time.time()), give_up) if deadline else None
    if timer:
        timer.start()
    last = ""
    try:
        for line in child.stdout:
            line = line.strip()
            if line and line != last:
                last = line
                print(f"  {line}", flush=True)
        child.wait()
    finally:
        if timer:
            timer.cancel()
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdout.close()
    if late.is_set():
        raise StemsError("Timed out separating the stems")
    return child.returncode, last


_PROGRESS = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_void_p)
_loaded = None
DONE, CANCELLED = 0, 2   # stems_separate's answers (separator/src/ffi.rs)


def _load():
    global _loaded
    if _loaded is None:
        try:
            lib = ctypes.CDLL(library())
            lib.stems_separate.restype = ctypes.c_int
            lib.stems_separate.argtypes = [ctypes.c_char_p] * 4 + [ctypes.c_uint32, _PROGRESS, ctypes.c_void_p,
                                                                   ctypes.c_char_p, ctypes.c_size_t]
        except (OSError, AttributeError) as e:
            raise StemsError(f"The stem separator does not load: {e}") from e
        _loaded = lib
    return _loaded


def cancel():
    """Ask a separation running in this process, as a library, to stop."""
    if _loaded is not None:
        _loaded.stems_cancel()


def _separate_here(mix_path, folder, ext, deadline):
    """Run the separation in this process, on the CPU. Raises StemsError."""
    lib = _load()
    late = threading.Event()
    last = [""]

    def say(line, _):
        try:
            text = line.decode(errors="replace").strip()
            if text and text != last[0]:
                last[0] = text
                print(f"  {text}", flush=True)
        except BaseException:   # nothing may leave a callback; printing fails once the job is being stopped
            lib.stems_cancel()

    def give_up():
        late.set()
        lib.stems_cancel()

    timer = threading.Timer(max(1, deadline - time.time()), give_up) if deadline else None
    if timer:
        timer.start()
    error = ctypes.create_string_buffer(2000)
    threads = os.environ.get("STEMS_THREADS", "").strip()
    try:
        code = lib.stems_separate(os.fsencode(Path(mix_path).resolve()), os.fsencode(folder.resolve()), ext.encode(),
                                  os.fsencode(model_dir()), int(threads or 0), _PROGRESS(say), None, error, len(error))
    finally:
        if timer:
            timer.cancel()
    if code == CANCELLED:
        raise StemsError("Timed out separating the stems" if late.is_set() else "Stopped")
    if code != DONE:
        raise StemsError(error.value.decode(errors="replace") or f"The stem separator answered {code}")


def _made(folder, ext):
    """The six stems a separation made in `folder`: [(name, Path)]. Raises StemsError when one is missing."""
    stems = [(name, folder / f"{name}.{ext}") for name in ALL_STEMS]
    missing = [name for name, path in stems if not (path.is_file() and path.stat().st_size)]
    if missing:
        raise StemsError(f"The separator did not make: {', '.join(missing)}")
    return stems


def separate(mix_path, folder, deadline=None):
    """Split `mix_path` into all six stems in `folder`: [(name, Path)]. When the GPU fails or the program crashes using it,
    it is run once more on the CPU. Raises StemsError."""
    info = check()
    folder = Path(folder)
    ext = mix_format_for(mix_path)
    if library():
        try:
            _separate_here(mix_path, folder, ext, deadline)
        finally:
            remove_temporary(folder)
        return _made(folder, ext)
    args = ["separate", "--input", str(Path(mix_path).resolve()), "--out", str(folder.resolve()), "--format", ext,
            "--models", str(model_dir())]
    threads = os.environ.get("STEMS_THREADS", "").strip()
    if threads:
        args += ["--threads", threads]
    device = "cpu" if os.environ.get("STEMS_DEVICE", "").strip().lower() == "cpu" else "auto"
    try:
        rc, why = _run([*args, "--device", device], deadline)
        if device == "auto" and info["devices"][0] != "cpu" and rc not in (0, ORDINARY_FAILURE, USAGE_FAILURE):
            print(f"  The GPU could not be used ({why or f'exit code {rc}'}); separating on the CPU instead...", flush=True)
            rc, why = _run([*args, "--device", "cpu"], deadline)
    finally:
        remove_temporary(folder)   # a killed separator leaves it behind, and it is large
    if rc:
        raise StemsError(why or f"The stem separator exited with {rc}")
    return _made(folder, ext)
