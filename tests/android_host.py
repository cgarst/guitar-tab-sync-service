"""Stands in for the Android app (android/): runs the server in Android mode and gives each runner a process of its own, one
at a time. FAKE_HOST_EVENTS names a file that gets a line for each thing the server asks of the app."""
import os, subprocess, sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))
os.environ["GPSYNC_ANDROID"] = "1"
import on_android  # noqa: E402
import server  # noqa: E402

JOB = "import sys; sys.path.insert(0, sys.argv[1]); import on_android; on_android.run_job(sys.argv[2], sys.argv[3])"


class Host:
    def note(self, text):
        path = os.environ.get("FAKE_HOST_EVENTS")
        if path:
            with open(path, "a") as f:
                f.write(text + "\n")

    def busy(self, on):
        self.note(f"busy {int(on)}")

    def run(self, command, job_id):
        self.note(f"start {command} {job_id}")
        code = subprocess.run([sys.executable, "-c", JOB, str(APP), command, job_id], stdin=subprocess.DEVNULL).returncode
        self.note(f"end {command} {job_id} {code}")


on_android.start(Host())
server.main()
