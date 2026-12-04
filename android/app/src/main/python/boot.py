"""Starts the service (app/, packed into the APK by android/prepare.py) in one of the app's processes."""
import os
import shutil
import sys
import zipfile
from pathlib import Path

RUNTIME = None


def setup(files, cache, native, runtime_zip, stamp, port, token, emulator):
    """Unpack this install's copy of the service, link the programs, and set the environment the service reads."""
    global RUNTIME
    files, cache, native = Path(files), Path(cache), Path(native)
    RUNTIME = files / "runtime" / stamp
    if not RUNTIME.is_dir():
        part = RUNTIME.with_name(f".{stamp}.{os.getpid()}")
        shutil.rmtree(part, ignore_errors=True)
        with zipfile.ZipFile(runtime_zip) as z:
            z.extractall(part)
        part.rename(RUNTIME)
    # Android runs programs only from the native library folder, which moves with every install: link to them.
    bin_dir = files / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, library in (("ffmpeg", "libffmpeg.so"), ("ffprobe", "libffprobe.so"), ("qjs", "libqjs.so")):
        link = bin_dir / f".{name}.{os.getpid()}"
        link.unlink(missing_ok=True)
        link.symlink_to(native / library)
        link.replace(bin_dir / name)
    os.environ.update(
        GPSYNC_ANDROID="1", DATA_DIR=str(files / "data"), UPSTREAM_DIR=str(RUNTIME / "upstream"),
        UPSTREAM_PYTHON="python",   # named in a job's command line only: Android jobs run inside Python
        HOST="127.0.0.1", PORT=str(port), PUBLIC_BASE_URL=f"http://127.0.0.1:{port}", AUTH_TOKEN=token,
        PATH=f"{bin_dir}:{os.environ.get('PATH', '')}", TMPDIR=str(cache), XDG_CACHE_HOME=str(cache),
        OPEN_LINK_TEMPLATE="majestictab://open?url={url}", OPEN_LINK_LABEL="MajesticTab",   # the desktop app's default
        STEMS_LIB=str(native / "libseparator.so"), STEMS_FFMPEG=str(bin_dir / "ffmpeg"), STEMS_THREADS="6")
    if emulator:
        os.environ["STEMS_NO_SME"] = "1"
    sys.path.insert(0, str(RUNTIME / "app"))


def serve(host, version, code):
    """Serve until the process ends. `version` and `code` are the installed app's."""
    for old in RUNTIME.parent.iterdir():
        if old != RUNTIME:
            shutil.rmtree(old, ignore_errors=True)
    import android_update
    import on_android
    import server
    on_android.start(host)
    android_update.start(host, version, code)
    server.main()


def run_job(command, job_id):
    import on_android
    on_android.run_job(command, job_id)
