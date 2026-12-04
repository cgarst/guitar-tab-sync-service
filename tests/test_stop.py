#!/usr/bin/env python3
"""Stopping a job ends its processes, cancels its StemDeck separation and removes the files it made: python3 tests/test_stop.py"""
import json, os, shutil, subprocess, sys, tempfile, threading, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT / "tests"))
from server import Server  # noqa: E402
import test_desktop  # noqa: E402  (its helpers; importing the class by name would run its tests here too)
from test_desktop import wait_for  # noqa: E402


class Stop(unittest.TestCase):
    setUp, start, healthy, start_job, beating = (
        getattr(test_desktop.Desktop, n) for n in ("setUp", "start", "healthy", "start_job", "beating"))

    def request(self, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, data=b"" if method == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def job(self, job_id):
        return json.loads(self.request(f"/api/job?id={job_id}")[1])

    def out(self, job_id):
        return self.tmp / "data" / "jobs" / job_id / "out"

    def stop(self, job_id):
        status, body = self.request(f"/api/job/stop?id={job_id}", "POST")
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_a_running_job_is_killed_and_its_files_removed(self):
        self.start()
        job_id = self.start_job()
        self.assertTrue(wait_for(self.beat.exists), "the job did not start")
        self.assertIn('action="/stop"', self.request(f"/job?id={job_id}")[1])
        (self.out(job_id) / "work").mkdir(exist_ok=True)
        (self.out(job_id) / "work" / "partial.mp3").write_bytes(b"x")
        v = self.stop(job_id)
        self.assertEqual((v["status"], v["stopped"], v["error"]), ("failed", True, "Stopped"))
        self.assertFalse(self.beating(), "a job's process outlived the stop")
        self.assertEqual(list(self.out(job_id).iterdir()), [])
        page = self.request(f"/job?id={job_id}")[1]
        self.assertIn("s-stopped", page)
        self.assertNotIn('action="/stop"', page)
        self.assertEqual(self.request(f"/api/job/stop?id={job_id}", "POST")[0], 409)
        self.assertEqual(self.request(f"/api/job?id={job_id}", "DELETE")[0], 200)
        self.assertEqual(self.request(f"/api/job/stop?id={job_id}", "POST")[0], 404)

    def test_a_queued_job_stops_and_the_next_one_can_run(self):
        self.start()
        first = self.start_job()
        self.assertTrue(wait_for(self.beat.exists))
        second = json.loads(self.request("/api/get?q=23063&force=1")[1])["id"]
        self.assertEqual(self.stop(second)["status"], "failed")
        self.assertEqual(self.job(first)["status"], "running")
        self.assertTrue(self.beating())
        self.stop(first)
        self.beat.unlink()
        third = self.start_job()
        self.assertTrue(wait_for(self.beat.exists), "the lock was not released")
        self.stop(third)

    def test_the_separation_is_cancelled_in_stemdeck(self):
        calls = []

        class StemDeck(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self):
                calls.append((self.command, self.path))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_DELETE = answer

        fake = Server(("127.0.0.1", 0), StemDeck)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        self.addCleanup(fake.shutdown)
        self.start(STEMDECK_URL=f"http://127.0.0.1:{fake.server_port}", STEMDECK_ENABLED="1")
        job_id = self.start_job()
        self.assertTrue(wait_for(self.beat.exists))
        (self.out(job_id) / "work").mkdir(exist_ok=True)
        (self.out(job_id) / "work" / "stemdeck-job").write_text("abc123")
        self.stop(job_id)
        self.assertTrue(wait_for(lambda: ("DELETE", "/api/jobs/abc123") in calls))
        self.assertIn(("POST", "/api/jobs/abc123/cancel"), calls)

    def test_stopping_a_stems_retry_keeps_the_earlier_files(self):
        self.start()
        job_id = "7-aaaaaa"
        d = self.tmp / "data" / "jobs" / job_id
        work = d / "out" / "work"
        work.mkdir(parents=True)
        for f in (d / "out" / "a_synced.gp", work / "a.gp", work / "a.mp3", work / "vocals.mp3", d / "out" / "a (stems).mpak"):
            f.write_bytes(b"x")
        (work / "resume.json").write_text(json.dumps({"gp": "a.gp", "mix": "a.mp3"}))
        (d / "job.json").write_text(json.dumps({"id": job_id, "song": "7", "status": "running", "created": "2026-01-01T00:00:00Z",
                                                "file": "a_synced.gp", "files": ["a_synced.gp"]}))
        (d / "stop").touch()
        env = {**self.env, "UPSTREAM_PYTHON": sys.executable}
        slow = self.tmp / "slow.py"
        slow.write_text("#!/bin/sh\nexec sleep 60\n")
        slow.chmod(0o755)
        if os.name == "nt":
            self.skipTest("uses a shell script as the job's Python")
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "stems", job_id], env={**env, "UPSTREAM_PYTHON": str(slow)},
                       check=True, timeout=30)
        v = self.job(job_id)
        self.assertEqual((v["status"], [f["name"] for f in v["files"]]), ("done", ["a_synced.gp"]))
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["a.gp", "a.mp3", "resume.json"])
        self.assertFalse((d / "stop").exists())


if __name__ == "__main__":
    unittest.main()
