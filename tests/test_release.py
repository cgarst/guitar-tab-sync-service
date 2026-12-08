#!/usr/bin/env python3
"""Offline tests for desktop/release.py: python3 tests/test_release.py"""
import hashlib, json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "desktop"))
import release
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import android_update


class Versions(unittest.TestCase):
    def test_each_channel_names_its_builds(self):
        self.assertEqual(release.new_version("0.1.0", "alpha", 7, {}), "0.1.0-alpha.7")
        self.assertEqual(release.new_version("0.1.0", "beta", 8, {"alpha": "0.1.0-alpha.7"}), "0.1.0-beta.8")
        self.assertEqual(release.new_version("0.1.0", "stable", 9, {"beta": "0.1.0-beta.8"}), "0.1.0")

    def test_order(self):
        versions = ["0.1.0-alpha.9", "0.1.0-alpha.10", "0.1.0-beta.1", "0.1.0", "0.1.1-alpha.1"]
        self.assertEqual(sorted(reversed(versions), key=release.order), versions)

    def test_a_build_nobody_would_move_to_is_refused(self):
        for channel, published in (("alpha", {"beta": "0.1.0-beta.1"}), ("alpha", {"stable": "0.1.0"}),
                                   ("beta", {"stable": "0.1.0"}), ("stable", {"stable": "0.1.0"})):
            with self.assertRaises(ValueError, msg=(channel, published)):
                release.new_version("0.1.0", channel, 20, published)

    def test_a_less_stable_channel_may_be_ahead(self):
        self.assertEqual(release.new_version("0.1.0", "stable", 20, {"alpha": "0.2.0-alpha.19"}), "0.1.0")


class LocalVersions(unittest.TestCase):
    def test_a_local_build_moves_to_the_next_release(self):
        version = release.local_version("0.1.0", {"alpha": "0.1.0-alpha.26"})
        self.assertEqual(version, "0.1.0-alpha.26.local")
        self.assertEqual(android_update.channel_of(version), "alpha")
        order = android_update.order
        self.assertLess(order("0.1.0-alpha.26"), order(version))
        for newer in ("0.1.0-alpha.27", "0.1.0-beta.1", "0.1.0"):
            self.assertLess(order(version), order(newer))

    def test_a_base_with_no_alpha_yet_starts_before_its_first(self):
        for published in ({}, {"alpha": "0.1.0-alpha.26"}):
            self.assertEqual(release.local_version("0.2.0", published), "0.2.0-alpha.0.local")


class Manifest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name in ("macos/Tab Sync_0.1.0_aarch64.app.tar.gz", "nsis/Tab Sync_0.1.0_x64-setup.exe"):
            for suffix in ("", ".sig"):
                path = self.tmp / "files" / (name + suffix)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{name}{suffix}\n")
        (self.tmp / "files" / "Tab.Sync_0.1.0_android-arm64.apk").write_bytes(b"apk")

    def write(self):
        return release.write_manifest("stable", "0.1.0", 12, "o/r", self.tmp / "files", self.tmp / "out")

    def test_every_platform_points_at_its_package(self):
        data = json.loads(self.write().read_text())
        self.assertEqual((data["version"], data["retired"]), ("0.1.0", False))
        self.assertEqual(data["platforms"]["darwin-aarch64"], {
            "url": "https://github.com/o/r/releases/download/v0.1.0/Tab.Sync_0.1.0_aarch64.app.tar.gz",
            "signature": "macos/Tab Sync_0.1.0_aarch64.app.tar.gz.sig"})
        self.assertEqual(sorted(data["platforms"]), ["darwin-aarch64", "windows-x86_64"])
        self.assertTrue((self.tmp / "out" / "Tab.Sync_0.1.0_x64-setup.exe").is_file())
        self.assertEqual(data["android"], {
            "url": "https://github.com/o/r/releases/download/v0.1.0/Tab.Sync_0.1.0_android-arm64.apk",
            "sha256": hashlib.sha256(b"apk").hexdigest(), "version_code": 12})
        found = android_update.parse_manifest(data)   # and the Android app reads it back
        self.assertEqual((found["version"], found["code"], found["retired"]), ("0.1.0", 12, False))
        self.assertIsNotNone(found["published"])

    def test_a_missing_apk_stops_the_release(self):
        (self.tmp / "files" / "Tab.Sync_0.1.0_android-arm64.apk").unlink()
        with self.assertRaises(ValueError):
            self.write()

    def test_a_missing_signature_stops_the_release(self):
        (self.tmp / "files" / "nsis" / "Tab Sync_0.1.0_x64-setup.exe.sig").unlink()
        with self.assertRaises(ValueError):
            self.write()


if __name__ == "__main__":
    unittest.main()
