"""The few things that differ between POSIX (Docker, macOS) and Windows (the desktop app)."""
import os
import signal
import subprocess

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl


def try_lock(f):
    """Take an exclusive lock on an open file without waiting. True when it is ours."""
    try:
        if WINDOWS:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def unlock(f):
    if WINDOWS:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(f, fcntl.LOCK_UN)


def kill_tree(proc, sig=None):
    """End a process started with start_new_session=True, along with everything it started."""
    if proc.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        os.killpg(proc.pid, sig or signal.SIGKILL)
    except ProcessLookupError:
        pass
