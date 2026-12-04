#!/usr/bin/env python3
"""Jobs the way the Android app runs them, with tests/android_host.py as the app: python3 tests/test_android.py
Each runner gets a process of its own, one at a time, and in it mpak_job.py and the downloader run without child processes."""
import json, os, subprocess, sys, unittest, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))
import platform_compat  # noqa: E402
import test_desktop  # noqa: E402
from test_desktop import wait_for  # noqa: E402

FAKE_UP = ROOT / "tests" / "fake_upstream_raw"
FAKE_STEMS = ROOT / "tests" / "fake_stems.py"
# mpak_job.py imports the downloader before running it, so these act only when run.
SLEEPING_SYNC = '''
import time
if __name__ == "__main__":
    print("sleeping", flush=True)
    time.sleep(600)
'''
DYING_SYNC = 'import os\nif __name__ == "__main__":\n    os._exit(9)\n'
CHATTY_SYNC = '''
import time
if __name__ == "__main__":
    while True:
        print("[download] 1.0% of 3MiB", end="\\r", flush=True)
        time.sleep(0.05)
'''


class Android(unittest.TestCase):
    def setUp(self):
        test_desktop.Desktop.setUp(self)
        self.events = self.tmp / "events"
        self.env.update(FAKE_HOST_EVENTS=str(self.events), UPSTREAM_PYTHON="python-that-must-not-be-started",
                        STEMS_BIN=str(FAKE_STEMS), STEMS_ENABLED="1", STEMS_DEVICE="", STEMS_LIB="",
                        GPSYNC_EXIT_ON_STDIN_EOF="0")

    def start(self, sync=None, **extra):
        if sync is None:
            extra.setdefault("UPSTREAM_DIR", str(FAKE_UP))
        else:
            (self.upstream / "sync.py").write_text(sync)
        p = subprocess.Popen([sys.executable, str(ROOT / "tests" / "android_host.py")], env={**self.env, **extra},
                             stdin=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self.end, p)
        self.assertTrue(wait_for(self.healthy), "the server did not start")
        return p

    healthy = test_desktop.Desktop.healthy

    def end(self, p):
        """End the stand-in app with its job processes, as Android does."""
        platform_compat.kill_tree(p)
        p.wait()

    def request(self, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, data=b"" if method == "POST" else None)
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.load(r)

    def begin(self, song="23063"):
        return self.request(f"/api/get?q={song}")["id"]

    def job(self, job_id):
        return self.request(f"/api/job?id={job_id}")

    def ended(self, job_id, seconds=60):
        self.assertTrue(wait_for(lambda: self.job(job_id)["status"] in ("done", "failed"), seconds), self.log(job_id))
        return self.job(job_id)

    def folder(self, job_id):
        return self.tmp / "data" / "jobs" / job_id

    def log(self, job_id):
        path = self.folder(job_id) / "log.txt"
        return path.read_text() if path.exists() else ""

    def lines(self):
        return self.events.read_text().split("\n")[:-1] if self.events.exists() else []

    def test_a_job_makes_every_output_without_starting_python(self):
        self.start()
        job_id = self.begin()
        v = self.ended(job_id)
        self.assertEqual(v["status"], "done", self.log(job_id))
        self.assertEqual([o["available"] for o in v["outputs"]], [True] * 5, self.log(job_id))
        log = self.log(job_id)
        self.assertIn("  | ", log, "the downloader's output is in the log")
        self.assertIn("(1/5) Fetching song metadata", log, "its step numbers do not pass for the job's")
        self.assertIn("[4/4]", log)
        self.assertFalse((self.folder(job_id) / "out" / "work").exists())
        self.assertTrue(wait_for(lambda: self.lines()[-1:] == ["busy 0"]), self.lines())
        self.assertEqual(self.lines()[0], "busy 1")

    def test_jobs_take_turns(self):
        self.start()
        first, second = self.begin("23063"), self.begin("23064")
        self.ended(first)
        self.ended(second)
        def turns():
            return [line.split()[:3] for line in self.lines() if line.startswith(("start", "end"))]

        # A job is done a moment before its process has ended.
        self.assertTrue(wait_for(lambda: len(turns()) >= 4), self.lines())
        self.assertEqual(turns(), [["start", "run", first], ["end", "run", first], ["start", "run", second], ["end", "run", second]])

    def test_a_running_job_stops(self):
        for sync in (SLEEPING_SYNC, CHATTY_SYNC):
            with self.subTest(chatty=sync is CHATTY_SYNC):
                self.setUp()
                p = self.start(sync)
                job_id = self.begin()
                self.assertTrue(wait_for(lambda: "  | " in self.log(job_id)), self.log(job_id))
                v = self.request(f"/api/job/stop?id={job_id}", "POST")
                self.assertEqual((v["status"], v.get("stopped")), ("failed", True), self.log(job_id))
                self.assertEqual(list((self.folder(job_id) / "out").iterdir()), [])
                self.assertTrue(wait_for(lambda: f"end run {job_id} 0" in self.lines()), self.lines())
                self.end(p)

    def test_a_waiting_job_stops_without_ever_starting(self):
        self.start(SLEEPING_SYNC)
        first, second = self.begin("23063"), self.begin("23064")
        self.assertTrue(wait_for(lambda: self.job(first)["status"] == "running"))
        v = self.request(f"/api/job/stop?id={second}", "POST")
        self.assertEqual((v["status"], v.get("stopped")), ("failed", True))
        self.assertNotIn(f"start run {second}", "\n".join(self.lines()))
        self.assertEqual(self.job(first)["status"], "running")
        self.request(f"/api/job/stop?id={first}", "POST")

    def test_a_job_whose_process_dies_is_failed(self):
        self.start(DYING_SYNC)
        job_id = self.begin()
        v = self.ended(job_id)
        self.assertEqual(v["status"], "failed")
        self.assertIn("ended unexpectedly", v["error"])

    def test_a_job_past_its_limit_fails(self):
        self.start(SLEEPING_SYNC, MPAK_JOB_TIMEOUT="3")
        v = self.ended(self.begin(), 40)
        self.assertEqual((v["status"], v["error"]), ("failed", "Timed out after 3s"))


if __name__ == "__main__":
    unittest.main()
