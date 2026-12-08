#!/usr/bin/env python3
"""Offline tests for MAX_LEVEL and ONLY_LEVEL: python3 tests/test_levels.py"""
import json, subprocess, sys, unittest

import test_mpak
from test_mpak import APP, ROOT

BASE = "Fake Artist - Song 23063"
UP_TO = {1: [" (lite).mpak"], 2: [" (lite).mpak", "_synced.gp"], 3: [" (full band).mpak", " (lite).mpak", "_synced.gp"],
         4: [" (full band + backing).mpak", " (full band).mpak", " (lite).mpak", "_synced.gp"]}


class MaxLevel(unittest.TestCase):
    # Borrowed rather than inherited, so that test_mpak's tests do not run again here.
    setUp, env, job = test_mpak.MpakJob.setUp, test_mpak.MpakJob.env, test_mpak.MpakJob.job

    def finished(self, **extra):
        data, job_id = self.tmp / "data", "23063-abc123"
        (data / "jobs" / job_id / "out").mkdir(parents=True)
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(
            {"id": job_id, "song": "23063", "status": "queued", "created": "2026-01-01T00:00:00Z"}))
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "run", job_id], check=True, timeout=90,
                       env=self.env(UPSTREAM_PYTHON=sys.executable, **extra))
        return job_id

    def call(self, command, max_level, only="", **params):
        env = self.env(PUBLIC_BASE_URL="http://h", MAX_LEVEL=str(max_level), ONLY_LEVEL=str(only),
                       **{f"v_{k}": v for k, v in params.items()})
        out = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), command], capture_output=True,
                             text=True, env=env, check=True, timeout=30).stdout
        head, body = out.split("\n\n", 1)
        return head, body

    def test_a_job_makes_nothing_above_the_limit(self):
        for level, suffixes in UP_TO.items():
            with self.subTest(level=level):
                p, out = self.job("23063", MAX_LEVEL=str(level))
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                made = sorted(x.name for x in out.iterdir() if x.name != "work-lite")
                self.assertEqual(made, sorted(BASE + s for s in suffixes))
                self.assertNotIn("stems", p.stdout.lower())
                for x in out.iterdir():
                    if x.is_file():
                        x.unlink()

    def test_files_above_the_limit_of_an_older_job_are_not_listed_or_served(self):
        job_id = self.finished()
        v = json.loads(self.call("api-job", 3, id=job_id)[1])
        self.assertEqual([o["level"] for o in v["outputs"]], [1, 2, 3])
        self.assertEqual(v["file"], f"{BASE} (full band).mpak")
        self.assertFalse(v["can_add_custom_stems"] or v["can_retry_stems"])
        self.assertNotIn("stems", json.dumps(v["files"]))
        self.assertIn("No such file", self.call("api-file", 3, id=job_id, name=f"{BASE} (AI stems).mpak")[1])
        self.assertIn("output must be best, band, gp or lite.", self.call("api-job", 3, id=job_id, output="stems")[1])
        page = self.call("job", 3, id=job_id)[1].split('<div id="live"')[1].split("<h2>Log</h2>")[0]
        self.assertIn("Level 3<", page)
        for hidden in ("Level 4", "Level 5", "Level 6"):
            self.assertNotIn(hidden, page)
        self.assertIn("not offered", self.call("api-custom-stems", 5, id=job_id, stems="https://youtu.be/AAAAAAAAAAA")[1])

    def test_the_front_page_and_integrations_name_only_what_is_offered(self):
        for level, subtitle in ((1, "Tab and YouTube sync."), (3, "Tab and full band audio."),
                                (4, "Tab, full band and backing audio."), (6, "Tab, full band and backing audio, and stems.")):
            with self.subTest(level=level):
                body = self.call("index", level)[1]
                self.assertIn(f'<p class="sub">{subtitle}</p>', body)
                self.assertEqual("output=stems" in body, level >= 5)
                self.assertEqual("output=backing" in body, level >= 4)

    def test_the_download_menu_offers_only_what_can_be_skipped(self):
        for level, shown, absent in ((1, ["<button>Download</button>"], ["Skip"]), (3, ["Skip Audio<"], ["Skip Stems", "+ Stems"]),
                                     (5, ["Skip Stems", "Skip Audio + Stems"], [])):
            with self.subTest(level=level):
                html = subprocess.run([sys.executable, "-c", "import gpsync; print(gpsync.download_button())"], cwd=APP,
                                      env=self.env(MAX_LEVEL=str(level)), capture_output=True, text=True, check=True).stdout
                for text in shown:
                    self.assertIn(text, html)
                for text in absent:
                    self.assertNotIn(text, html)

    def test_at_level_1_every_download_is_a_level_1_download(self):
        job_id = self.finished(MAX_LEVEL="1")
        v = json.loads(self.call("api-job", 1, id=job_id)[1])
        self.assertEqual((v["status"], v["file"]), ("done", f"{BASE} (lite).mpak"))
        self.assertEqual([o["level"] for o in v["outputs"]], [1])

    def test_only_one_level_is_made(self):
        for level, suffix in ((2, "_synced.gp"), (3, " (full band).mpak"), (4, " (full band + backing).mpak"),
                              (5, " (AI stems).mpak"), (6, " (full band).mpak")):
            with self.subTest(level=level):
                p, out = self.job("23063", ONLY_LEVEL=str(level))
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual([x.name for x in out.iterdir() if x.is_file()], [BASE + suffix])
                (out / (BASE + suffix)).unlink()

    def test_only_one_level_is_shown_without_level_numbers(self):
        job_id = self.finished()   # made without the setting, so it has every file
        for level in range(1, 7):
            with self.subTest(level=level):
                v = json.loads(self.call("api-job", 6, only=level, id=job_id)[1])
                self.assertEqual([o["level"] for o in v["outputs"]], [level] if level < 6 else [])
                self.assertEqual(len(v["files"]), 1 if level < 6 else 0)
                for page in (self.call("job", 6, only=level, id=job_id)[1], self.call("index", 6, only=level)[1]):
                    self.assertNotRegex(page, r"Level \d")
                    self.assertNotIn("output=", page)
                    self.assertNotIn("Skip ", page.split("<main>")[1])

    def test_only_stems_that_cannot_be_made_fails_the_job_with_the_reason(self):
        job_id = self.finished(ONLY_LEVEL="5", STEMS_ENABLED="0")
        v = json.loads(self.call("api-job", 6, only=5, id=job_id)[1])
        self.assertEqual(v["status"], "failed")
        self.assertIn("Stems are turned off", v["error"])

    def test_a_bad_value_is_refused(self):
        for value in ("0", "7", "three"):
            p = subprocess.run([sys.executable, "-c", "import levels"], cwd=APP, env=self.env(MAX_LEVEL=value),
                               capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("MAX_LEVEL must be", p.stderr)


if __name__ == "__main__":
    unittest.main()
