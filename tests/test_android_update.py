#!/usr/bin/env python3
"""Offline tests for the Android app's updater: python3 tests/test_android_update.py"""
import hashlib, json, os, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import android_update as au

NOW = 1_800_000_000


def found(version, code=100, days_old=1, retired=False):
    return {"version": version, "code": code, "published": NOW - days_old * 86400, "retired": retired}


def run(current, chosen, alpha=None, beta=None, stable=None, code=1):
    return au.decide(current, code, chosen, {"alpha": alpha, "beta": beta, "stable": stable}, NOW)


class Decisions(unittest.TestCase):
    def test_order(self):
        versions = ["0.1.0-alpha.9", "0.1.0-alpha.10", "0.1.0-beta.1", "0.1.0", "0.1.1-alpha.1"]
        self.assertEqual(sorted(reversed(versions), key=au.order), versions)

    def test_a_build_starts_on_its_own_channel(self):
        self.assertEqual([au.channel_of(v) for v in ("0.1.0-alpha.7", "0.1.0-beta.7", "0.1.0")], ["alpha", "beta", "stable"])

    def test_the_highest_accepted_version_wins(self):
        self.assertEqual(run("0.1.0-alpha.5", "alpha", found("0.1.0-alpha.5"), found("0.1.0-beta.6"))[0], "beta")
        self.assertEqual(run("0.1.0-beta.1", "beta", found("0.3.0-alpha.9"), found("0.1.0-beta.1")),
                         (None, None, "0.1.0-beta.1"))

    def test_a_stopped_channel_suggests_another(self):
        for stable in (found("0.1.0", days_old=91), found("0.1.0", retired=True), None):
            self.assertEqual(run("0.1.0", "stable", found("0.2.0-alpha.3"), found("0.2.0-beta.4"), stable)[:2], (None, "beta"))
        self.assertIsNone(run("0.1.0", "stable", found("0.2.0-alpha.3"), stable=found("0.1.0", days_old=89))[1])

    def test_a_build_android_would_refuse_is_not_offered(self):
        self.assertIsNone(run("0.1.1", "alpha", alpha=found("0.2.0-alpha.10", code=10), code=11)[0])

    def test_a_failed_check_is_not_up_to_date(self):
        with self.assertRaises(ValueError):
            run("0.1.0", "stable", stable=OSError("offline"))
        self.assertEqual(run("0.1.0", "stable", alpha=OSError("offline"), stable=found("0.1.0"))[0], None)


class Updating(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.installed, self.jobs = [], 0
        os.environ["TABSYNC_UPDATE_BASE"] = self.tmp.as_uri()
        self.addCleanup(os.environ.pop, "TABSYNC_UPDATE_BASE")
        self.publish(b"new apk", hashlib.sha256(b"new apk").hexdigest())
        real = au.fetch_release   # a missing file is what a 404 is to the real addresses
        au.fetch_release = lambda c: real(c) if (self.tmp / f"{c}.json").exists() else None
        self.addCleanup(setattr, au, "fetch_release", real)
        self.updater = self.make()

    def make(self):
        return au.Updater("0.1.0-alpha.1", 1, self.tmp / "data", self.tmp / "cache",
                          lambda path: self.installed.append(Path(path).read_bytes()), lambda: self.jobs)

    def publish(self, apk, sha256):
        (self.tmp / "app.apk").write_bytes(apk)
        (self.tmp / "alpha.json").write_text(json.dumps({"version": "0.1.0-alpha.2", "android": {
            "url": (self.tmp / "app.apk").as_uri(), "sha256": sha256, "version_code": 2}}))

    def settle(self):
        for _ in range(500):
            s = self.updater.status()
            if s["phase"] in ("idle", "installing") and (s["phase"] == "idle" or self.installed):
                return s
            time.sleep(0.01)
        self.fail(self.updater.status())

    def test_check_then_install_waits_for_jobs(self):
        self.updater.check()
        self.assertEqual(self.settle()["update"]["version"], "0.1.0-alpha.2")
        self.jobs = 1
        self.updater.install(False)
        self.assertEqual((self.settle()["busy"], self.installed), (1, []))
        self.updater.install(True)
        self.settle()
        self.assertEqual(self.installed, [b"new apk"])
        self.updater.result("confirm", "")
        self.assertEqual((self.updater.status()["phase"], self.updater.status()["note"]), ("idle", au.CONFIRM))
        self.updater.result("failed", "signatures differ")
        self.assertIn("signatures differ", self.updater.status()["error"])

    def test_a_damaged_download_is_not_installed(self):
        self.publish(b"cut off", "0" * 64)
        self.updater.check()
        self.settle()
        self.updater.install(False)
        self.assertIn("damaged", self.settle()["error"])
        self.assertEqual(self.installed, [])

    def test_settings_are_kept(self):
        self.updater.settings("stable", False)
        self.settle()
        s = self.make().status()
        self.assertEqual((s["channel"], s["automatic"]), ("stable", False))


if __name__ == "__main__":
    unittest.main()
