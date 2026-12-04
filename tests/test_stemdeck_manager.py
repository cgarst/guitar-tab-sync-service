#!/usr/bin/env python3
"""Offline tests for the desktop app's StemDeck management: python3 tests/test_stemdeck_manager.py
The released package is replaced by a zip holding a stand-in "StemDeck": it reads the port from its settings.json, logs it
the way StemDeck's backend does, and answers as tests/fake_stemdeck.py."""
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, unittest, zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
import stemdeck, stemdeck_manager as manager  # noqa: E402

STAND_IN = '''
import json, os, runpy, sys
from pathlib import Path
data = Path(os.environ["STEMDECK_DATA_DIR"])
settings = json.loads((data / "settings.json").read_text())
leaked = [k for k in ("AUTH_TOKEN", "GPSYNC_STEMDECK_DIR", "PYTHONPATH") if k in os.environ]
(data / "seen.json").write_text(json.dumps({"settings": settings, "leaked": leaked, "jobs": os.environ["STEMDECK_JOBS_DIR"]}))
# StemDeck may not get the port it was asked for; the log line is what counts.
port = settings["port"]
if (data / "other-port").exists():
    port = int((data / "other-port").read_text())
(data / "logs").mkdir(exist_ok=True)
(data / "logs" / "backend.log").write_text(f"INFO:     Uvicorn running on http://127.0.0.1:{port} (Press CTRL+C to quit)\\n")
sys.argv = ["fake", str(port)]
runpy.run_path(os.environ["FAKE_STEMDECK"], run_name="__main__")
'''


def wait_for(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        manager._forget()
        if check():
            return True
        time.sleep(0.1)
    return False


class Manager(unittest.TestCase):
    def setUp(self):
        self.windows = []   # what was asked of StemDeck's window: True to show, False to put away
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "stemdeck"
        self.archive = self.tmp / "StemDeck-test.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("backend\\stand_in.py", STAND_IN)   # backslashes, like the real Windows release
        self.sha = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        env = {"GPSYNC_STEMDECK_DIR": str(self.base), "FAKE_STEMDECK": str(ROOT / "tests" / "fake_stemdeck.py"),
               "AUTH_TOKEN": "sekret", "STEMDECK_URL": "http://external:1", "STEMDECK_ENABLED": "1"}
        for p in (mock.patch.dict(os.environ, env),
                  mock.patch.object(manager, "enabled", lambda: True),
                  mock.patch.object(manager, "external_app", lambda: None),   # not whatever this computer has
                  mock.patch.object(manager, "set_window", lambda pid, show: self.windows.append(show)),
                  mock.patch.object(manager, "variant", lambda: "standard"),
                  mock.patch.object(manager, "needed_bytes", lambda: 1),
                  mock.patch.object(manager, "package", lambda: (self.archive.as_uri(), self.sha)),
                  mock.patch.object(manager, "command",
                                    lambda: [sys.executable, str(self.base / "app" / "backend" / "stand_in.py")])):
            p.start()
            self.addCleanup(p.stop)
        manager._error = ""
        manager._forget()
        self.addCleanup(manager.uninstall)

    def state(self):
        return manager.status()["state"]

    def install(self):
        manager.act("install")
        self.assertTrue(wait_for(lambda: self.state() == "running"), manager.status())

    def test_install_runs_it_and_finds_its_port(self):
        self.assertEqual(self.state(), "absent")
        self.assertEqual(stemdeck.configured_url(), "http://external:1")
        self.install()
        seen = json.loads((self.base / "data" / "seen.json").read_text())
        self.assertEqual(manager.status()["url"], f"http://127.0.0.1:{seen['settings']['port']}")
        self.assertEqual(stemdeck.configured_url(), manager.status()["url"], "jobs use our copy while it runs")
        self.assertFalse(seen["settings"]["allow_network"])
        self.assertEqual(seen["jobs"], str(self.base / "data" / "jobs"))
        self.assertEqual(seen["leaked"], [], "this app's settings and token are not passed on")

    def test_the_window_is_put_away_once_ready_and_can_be_shown(self):
        self.install()
        self.assertTrue(wait_for(lambda: False in self.windows), "the window was not put away")
        self.assertNotIn(True, self.windows)
        self.assertTrue(json.loads((self.base / "installed.json").read_text())["set_up"])
        manager.act("show")
        self.assertEqual((self.windows[-1], manager.status()["error"]), (True, ""))

    def test_a_start_that_waits_for_the_user_comes_back_into_view(self):
        manager._tuck_when_ready(lambda: [1], lambda: False, early=True, patience=1)
        self.assertTrue(wait_for(lambda: True in self.windows, 10))
        self.assertIn(False, self.windows[:-1])

    def test_the_logged_port_wins_over_the_requested_one(self):
        self.install()
        manager.act("stop")
        other = manager._free_port()
        (self.base / "data" / "other-port").write_text(str(other))
        manager.act("start")
        self.assertTrue(wait_for(lambda: manager.url() == f"http://127.0.0.1:{other}"), manager.status())

    def test_quit_run_again_and_uninstall(self):
        self.install()
        pid = manager._pid()
        manager.act("stop")
        manager._forget()
        self.assertEqual(self.state(), "stopped")
        self.assertIsNone(manager._identity(pid))
        self.assertEqual(stemdeck.configured_url(), "http://external:1")
        manager.act("start")
        self.assertTrue(wait_for(lambda: self.state() == "running"))
        pid = manager._pid()
        manager.act("uninstall")
        self.assertEqual((self.state(), manager.status()["error"]), ("absent", ""))
        self.assertFalse(self.base.exists())
        self.assertTrue(wait_for(lambda: manager._identity(pid) is None))

    def test_an_own_stemdeck_is_offered_for_opening_and_found_by_its_log(self):
        data = self.tmp / "own-data"
        (data / "logs").mkdir(parents=True)
        app = self.tmp / "StemDeck.app"
        port = manager._free_port()
        server = subprocess.Popen([sys.executable, str(ROOT / "tests" / "fake_stemdeck.py"), str(port)])
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        with mock.patch.object(manager, "external_app", lambda: app), mock.patch.object(manager, "_external_data", lambda a: data):
            self.assertEqual((self.state(), manager.url()), ("external", ""))
            (data / "logs" / "backend.log").write_text(f"INFO:     Uvicorn running on https://0.0.0.0:8443 (x)\n"
                                                       f"INFO:     Uvicorn running on http://0.0.0.0:{port} (x)\n")
            self.assertTrue(wait_for(lambda: manager.url() == f"http://127.0.0.1:{port}"), manager.status())
            self.assertEqual(stemdeck.configured_url(), f"http://127.0.0.1:{port}")
            manager.act("uninstall")
            self.assertTrue(data.is_dir(), "the user's StemDeck is never removed")

    def test_a_changed_download_is_not_installed(self):
        self.sha = "0" * 64
        manager.act("install")
        self.assertTrue(wait_for(lambda: self.state() != "installing"))
        self.assertEqual(self.state(), "absent")
        self.assertIn("checksum mismatch", manager.status()["error"])
        self.assertFalse((self.base / "app").exists())


class Packages(unittest.TestCase):
    def pick(self, system, machine, gpu):
        with mock.patch("platform.system", lambda: system), mock.patch("platform.machine", lambda: machine), \
                mock.patch.object(manager, "has_nvidia_gpu", lambda: gpu):
            return manager.package()[0].rsplit("/", 1)[-1]

    def test_windows_gets_the_package_for_its_gpu(self):
        self.assertEqual(self.pick("Windows", "AMD64", True), "StemDeck-Windows-x64.NVIDIA.zip")
        self.assertEqual(self.pick("Windows", "AMD64", False), "StemDeck-Windows-x64.zip")
        self.assertEqual(self.pick("Darwin", "arm64", True), "StemDeck-macOS-arm64.dmg")
        self.assertEqual(self.pick("Darwin", "x86_64", False), "StemDeck-macOS-x64.dmg")

    def test_every_package_is_pinned(self):
        for name, sha in [*manager.PACKAGES.values(), manager.NVIDIA_PACKAGE]:
            self.assertRegex(sha, r"^[0-9a-f]{64}$", name)


if __name__ == "__main__":
    unittest.main()
