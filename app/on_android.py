"""Running jobs on Android (android/), where the app cannot start Python as a program.

The server runs in the app's own process. Each runner (gpsync's `run`, `stems`, `lite` or `add`) gets a fresh process of
its own, the app's `:job` service, one at a time; there the runner's "child process", mpak_job.py, and the downloader's
sync.py run inside Python, with their own working folder, environment and output. Ending the process ends whatever they
left running. Stdlib only.
"""
import io
import os
import runpy
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

ENABLED = os.environ.get("GPSYNC_ANDROID") == "1"
RUNNERS = {"run": "run", "stems": "run_stems", "lite": "run_add_lite", "add": "run_add", "custom": "run_custom"}   # command -> gpsync function
STOP_GRACE = 10   # seconds a stopped job has to end before its runner goes on without it

# ---- the server's process: the queue ----
_pending = []   # (command, job id) still to run
_changed = threading.Condition()
_host = None


def start(host):
    """Begin running queued jobs. `host` is the app: host.run(command, job_id) runs that runner in a new job process and
    returns when the process has ended; host.busy(bool) says whether there is work, so the app can stay awake for it."""
    global _host
    _host = host
    threading.Thread(target=_dispatch, daemon=True).start()


def spawn(command, job_id):
    with _changed:
        _pending.append((command, job_id))
        if _host:
            _host.busy(True)   # at once: the app may only start working while someone is looking at it
        _changed.notify()


def _dispatch():
    import gpsync
    while True:
        with _changed:
            _changed.wait_for(lambda: _pending)
            command, job_id = _pending.pop(0)
        try:
            _host.run(command, job_id)
        except Exception:
            traceback.print_exc()
        try:
            gpsync.runner_ended(job_id)
        except Exception:
            traceback.print_exc()
        with _changed:
            if not _pending:
                _host.busy(False)


def stop_queued(job_id):
    """End a job that is still waiting for its turn: its runner, asked to stop, only has to record that."""
    import gpsync
    with _changed:
        mine = [item for item in _pending if item[1] == job_id]
        for item in mine:
            _pending.remove(item)
    for command, _ in mine:
        getattr(gpsync, RUNNERS[command])(job_id)


def stop_all():
    """Stop every job, for when the system says the app's time for background work is up."""
    import gpsync
    for job in gpsync.all_jobs():
        if job["status"] in ("queued", "running"):
            threading.Thread(target=gpsync.stop_job, args=(job["id"],), daemon=True).start()


# ---- a job's process ----
def run_job(command, job_id):
    import gpsync
    use_quickjs()
    getattr(gpsync, RUNNERS[command])(job_id)


def use_quickjs():
    """The downloader looks only for Deno, which there is none of for Android: give yt-dlp the app's QuickJS."""
    upstream = Path(os.environ.get("UPSTREAM_DIR", ""))
    qjs = shutil.which("qjs")
    if qjs and (upstream / "utils.py").is_file():
        sys.path.insert(0, str(upstream))
        import utils
        utils.get_js_runtimes = lambda: {"quickjs": {"path": qjs}}


class _Output(io.TextIOBase):
    """sys.stdout of a script run in this process. Once `cancelled`, writing ends the script: nothing else can interrupt a
    thread that is downloading."""
    encoding = "utf-8"

    def __init__(self, write):
        self._write = write
        self._lock = threading.RLock()
        self.cancelled = False

    def writable(self):
        return True

    def write(self, text):
        if self.cancelled:
            raise SystemExit("Stopped")
        with self._lock:
            self._write(text)
        return len(text)


def _exit_code(path):
    """Run a script as the main program. Returns the exit code it would have had, after printing what it would have."""
    try:
        runpy.run_path(path, run_name="__main__")
    except SystemExit as e:
        if e.code is None or isinstance(e.code, int):
            return e.code or 0
        print(e.code, file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    return 0


def run_script(command, cwd, on_line):
    """Run `command` ([script, argument, ...]) in `cwd`, passing each line it prints to on_line(line, out), where `out` is
    where this script's own output was going. Returns the exit code."""
    out, err, argv, here = sys.stdout, sys.stderr, sys.argv, os.getcwd()
    part = [""]

    def write(text):
        *lines, part[0] = (part[0] + text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for line in lines:
            on_line(line, out)

    sys.stdout = sys.stderr = _Output(write)
    sys.argv = [str(c) for c in command]
    os.chdir(cwd)
    try:
        return _exit_code(sys.argv[0])
    finally:
        sys.stdout, sys.stderr, sys.argv = out, err, argv
        os.chdir(here)
        if part[0]:
            on_line(part[0], out)


def run_child(cmd, cwd, log, env, timeout, on_tick=None, should_stop=None, waiting=None):
    """gpsync.run_child without a child process: `cmd` is [python, script, argument, ...], and the script runs on a thread
    of this process, which runs nothing else meanwhile."""
    import gpsync
    import stems
    if should_stop and should_stop():
        raise gpsync.Stopped()

    def write(text):
        log.write(text.encode("utf-8", "replace"))

    output, result = _Output(write), []
    saved = dict(os.environ), os.getcwd(), sys.argv, sys.stdout, sys.stderr
    os.environ.clear()
    os.environ.update(env)
    os.chdir(cwd)
    sys.argv = [str(c) for c in cmd[1:]]
    sys.stdout = sys.stderr = output
    worker = threading.Thread(target=lambda: result.append(_exit_code(str(cmd[1]))), daemon=True)

    def end():
        output.cancelled = True
        until = time.monotonic() + STOP_GRACE
        while worker.is_alive() and time.monotonic() < until:
            stems.cancel()
            worker.join(0.1)

    try:
        worker.start()
        deadline = time.monotonic() + timeout
        seen = time.monotonic()
        while True:
            worker.join(0.5)
            if not worker.is_alive():
                return result[0] if result else 1
            if on_tick:
                on_tick()
            current = time.monotonic()
            if waiting and waiting.exists():
                deadline += current - seen
            seen = current
            if should_stop and should_stop():
                end()
                raise gpsync.Stopped()
            if current > deadline:
                end()
                raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        environ, here, sys.argv, sys.stdout, sys.stderr = saved
        os.environ.clear()
        os.environ.update(environ)
        os.chdir(here)
