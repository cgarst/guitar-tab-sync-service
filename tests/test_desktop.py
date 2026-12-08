#!/usr/bin/env python3
"""Offline tests for what the desktop app relies on: python3 tests/test_desktop.py
The server listens where HOST says, and when its standard input closes it exits and takes its running jobs with it. A job
that runs past its time limit is killed with everything it started."""
import json, os, socket, subprocess, sys, tempfile, time, unittest, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(APP))

# A stand-in for sync.py that starts a grandchild, which keeps writing to a file, and then hangs.
HANGING_SYNC = '''
import subprocess, sys, time
beat = __file__ + ".beat"
subprocess.Popen([sys.executable, "-c", "import sys,time\\nwhile True:\\n open(sys.argv[1],'a').write('x'); time.sleep(0.1)", beat])
time.sleep(600)
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


class Desktop(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.upstream = self.tmp / "upstream"
        self.upstream.mkdir()
        (self.upstream / "sync.py").write_text(HANGING_SYNC)
        self.beat = self.upstream / "sync.py.beat"
        self.port = free_port()
        self.env = {**os.environ, "DATA_DIR": str(self.tmp / "data"), "UPSTREAM_DIR": str(self.upstream),
                    "UPSTREAM_PYTHON": sys.executable, "HOST": "127.0.0.1", "PORT": str(self.port),
                    "GPSYNC_EXIT_ON_STDIN_EOF": "1", "AUTH_TOKEN": "", "STEMS_ENABLED": "0", "YOUTUBE_PROXY_URL": ""}

    def start(self, **extra):
        p = subprocess.Popen([sys.executable, str(APP / "server.py")], stdin=subprocess.PIPE, env={**self.env, **extra})
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.assertTrue(wait_for(self.healthy), "the server did not start")
        return p

    def healthy(self):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=1).close()
            return True
        except OSError:
            return False

    def start_job(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/get?q=23063", timeout=10) as r:
            return json.load(r)["id"]

    def beating(self):
        size = self.beat.stat().st_size
        time.sleep(0.6)
        return self.beat.stat().st_size > size

    def test_closing_stdin_stops_the_server_and_its_jobs(self):
        p = self.start()
        self.start_job()
        self.assertTrue(wait_for(self.beat.exists), "the job did not start")
        p.stdin.close()
        p.wait(timeout=20)
        self.assertFalse(self.beating(), "a job's process outlived the server")

    def test_a_job_past_its_limit_is_killed_with_its_processes(self):
        p = self.start(MPAK_JOB_TIMEOUT="3")
        job_id = self.start_job()

        def failed():
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/job?id={job_id}", timeout=10) as r:
                return json.load(r)["status"] == "failed"

        self.assertTrue(wait_for(failed, 30))
        self.assertFalse(self.beating(), "a job's process outlived the time limit")
        p.stdin.close()
        p.wait(timeout=20)

    def test_health_counts_what_quitting_would_stop(self):
        p = self.start(GPSYNC_DESKTOP="1")

        def active():
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=10) as r:
                return json.load(r)["active"]

        self.assertEqual(active(), 0)
        self.start_job()
        self.assertEqual(active(), 1)
        p.stdin.close()
        p.wait(timeout=20)

    def test_only_the_desktop_app_has_a_settings_dialog(self):
        def front_page(**env):
            p = self.start(**env)
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
                text = r.read().decode()
            p.stdin.close()
            p.wait(timeout=20)
            return text

        self.assertIn('<dialog id="settings"', front_page(GPSYNC_DESKTOP="1"))
        self.assertNotIn('<dialog id="settings"', front_page(GPSYNC_DESKTOP="0"))

    def test_the_integrations_dialog_carries_the_token(self):
        self.start(AUTH_TOKEN="sekret", PUBLIC_BASE_URL=f"http://127.0.0.1:{self.port}", GPSYNC_DESKTOP="1")
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/?token=sekret", timeout=10) as r:
            text = r.read().decode()
        self.assertIn(f'value="http://127.0.0.1:{self.port}/api/get?q=%s&amp;first=1&amp;token=sekret"', text)
        self.assertIn(">Integrations</button>", text)
        self.assertNotIn("<h2>MajesticTab</h2>", text)


if __name__ == "__main__":
    unittest.main()
