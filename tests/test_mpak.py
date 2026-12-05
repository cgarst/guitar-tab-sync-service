#!/usr/bin/env python3
"""Offline tests for MPAK output: python3 tests/test_mpak.py
Uses tests/fake_upstream and tests/fake_stems.py. The pack is also validated with the reference tool from the public
MusicPackSpec repository, which is cloned once into the system temp directory (needs git, node 22+, npm and network;
the validation is skipped when any is missing)."""
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, unittest, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
FAKE_UP = ROOT / "tests" / "fake_upstream_raw"
FAKE_STEMS = ROOT / "tests" / "fake_stems.py"
sys.path.insert(0, str(APP))
import mpak  # noqa: E402
import platform_compat  # noqa: E402
SPEC_REPO = "https://github.com/cgarst/MusicPackSpec.git"
SPEC = Path(tempfile.gettempdir()) / "MusicPackSpec-reference"


def spec_cli():
    """Return the path of the reference validator from the public repo, cloning it on first use; None if unavailable."""
    cli = SPEC / "reference" / "js" / "bin" / "mpak.js"
    js = SPEC / "reference" / "js"
    try:
        if not cli.is_file():
            shutil.rmtree(SPEC, ignore_errors=True)
            subprocess.run(["git", "clone", "--depth", "1", SPEC_REPO, str(SPEC)], check=True, capture_output=True, timeout=120)
        if not (js / "node_modules").is_dir():
            subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=js, check=True, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    return cli
STEMS = ["vocals", "drums", "bass", "guitar", "piano", "other"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def env(self, **extra):
        return {**os.environ, "UPSTREAM_DIR": str(FAKE_UP), "STEMS_BIN": str(FAKE_STEMS), "STEMS_ENABLED": "1",
                "STEMS_DEVICE": "", "DATA_DIR": str(self.tmp / "data"), "PYTHONUNBUFFERED": "1", **extra}

    def job(self, song, **extra):
        out = self.tmp / "out"
        out.mkdir(exist_ok=True)
        p = subprocess.run([sys.executable, str(APP / "mpak_job.py"), "--song", song], cwd=out,
                           capture_output=True, text=True, env=self.env(**extra), timeout=60)
        return p, out


class PlayedBars(unittest.TestCase):
    def score(self, *bars):
        path = Path(tempfile.mkdtemp()) / "t.gp"
        self.addCleanup(shutil.rmtree, path.parent)
        xml = "".join(f"<MasterBar>{b}</MasterBar>" for b in bars)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("Content/score.gpif", f"<GPIF><MasterBars>{xml}</MasterBars></GPIF>")
        return path

    def test_repeats_and_endings_are_expanded(self):
        opens = '<Repeat start="true" end="false" count="0"/>'
        closes = '<Repeat start="false" end="true" count="{}"/>'
        self.assertEqual(mpak.played_bars(self.score("", "")), 2)
        self.assertEqual(mpak.played_bars(self.score(opens, closes.format(4), "")), 9)
        self.assertEqual(mpak.played_bars(self.score(opens, "<AlternateEndings>1</AlternateEndings>" + closes.format(2),
                                                     "<AlternateEndings>2</AlternateEndings>", "")), 5)
        self.assertIsNone(mpak.played_bars(self.score("<Directions><Jump>DaCapo</Jump></Directions>")))

    def test_bar_times_past_the_last_bar_are_left_off(self):
        bars = mpak.played_bars(self.score("", ""))
        self.assertEqual(mpak.build_sync([0.0, 1.0, 2.0, 3.0], None, 1, bars=bars)["points"], [0.0, 1.0])
        self.assertEqual(mpak.build_sync([0.0], None, 1, bars=bars)["points"], [0.0])
        self.assertEqual(mpak.build_sync([0.0, 1.0, 2.0], None, 1)["points"], [0.0, 1.0, 2.0])


class MpakJob(Base):
    """One job makes every output that applies: the Guitar Pro file, a full band + backing pack and a stems pack."""

    def names(self, out):
        return sorted(x.name for x in out.iterdir())

    def test_everything_that_applies(self):
        p, out = self.job("23063", SOURCE_URL="https://tabs.example.test")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.names(out), ["Fake Artist - Song 23063 (AI stems).mpak", "Fake Artist - Song 23063 (full band + backing).mpak",
                                           "Fake Artist - Song 23063 (full band).mpak", "Fake Artist - Song 23063 (lite).mpak", "Fake Artist - Song 23063_synced.gp"])
        self.assertFalse((out / "work").exists(), "temp files are cleaned up")
        self.assertIn("[4/4]", p.stdout)
        stems_pack = out / "Fake Artist - Song 23063 (AI stems).mpak"
        z = zipfile.ZipFile(stems_pack)
        self.assertEqual(z.namelist()[0], "manifest.json")
        m = json.loads(z.read("manifest.json"))
        self.assertEqual(m["song"], {"title": "Song 23063", "artist": "Fake Artist"})
        score = m["scores"][0]
        self.assertEqual(hashlib.sha256(z.read(score["path"])).hexdigest(), score["sha256"])
        self.assertEqual(score["size"], len(z.read(score["path"])))
        self.assertEqual(score["origin"], "tabs.example.test", "origin is the source's host name (SPEC 6.4)")
        self.assertEqual(len(m["recordings"]), 1, "the stems are the mix's stem layer, not recordings of their own")
        mix = m["recordings"][0]
        stems = mix["stems"]
        self.assertEqual((mix["role"], mix["stemsComplete"]), ("original", True))
        self.assertEqual([s["type"] for s in mix["sources"]], ["youtube"], "the stems are the mix's audio")
        self.assertEqual(mix["sources"][0]["videoId"], "AAAAAAAAAAA")
        self.assertEqual(sorted(n for n in z.namelist() if n.startswith("audio/")), sorted(f"audio/{s}.mp3" for s in STEMS))
        self.assertEqual([s["id"] for s in stems], STEMS)
        for s in stems:
            self.assertNotIn("role", s)
            self.assertNotIn("stemOf", s)
            src = s["sources"][0]
            self.assertEqual(src["mime"], "audio/mpeg")
            self.assertEqual(hashlib.sha256(z.read(src["path"])).hexdigest(), src["sha256"])
        self.assertEqual({s["id"]: s["stem"]["instrument"] for s in stems}["piano"], "keys")
        sync = json.loads(z.read("sync/mix.json"))
        self.assertEqual((sync["anchorType"], sync["revisionId"], sync["videoId"]), ("bar", 1234, "AAAAAAAAAAA"))
        self.assertEqual(sync["points"][0], 0.5)
        self.assertEqual(len(sync["points"]), 8)
        entry = m["entries"]["sync/mix.json"]
        self.assertEqual(entry["sha256"], hashlib.sha256(z.read("sync/mix.json")).hexdigest())
        self.validate_against_spec(stems_pack)

    def test_full_band_and_backing_pack_has_a_sync_file_for_each(self):
        p, out = self.job("23063")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pack = out / "Fake Artist - Song 23063 (full band + backing).mpak"
        z = zipfile.ZipFile(pack)
        m = json.loads(z.read("manifest.json"))
        mix, backing = m["recordings"]
        self.assertEqual((mix["id"], mix["role"]), ("mix", "original"))
        self.assertNotIn("stems", mix)
        self.assertEqual((backing["id"], backing["role"]), ("backing", "backing"))
        self.assertEqual(backing["sources"][1]["videoId"], "BBBBBBBBBBB")
        self.assertEqual(mix["sync"], {"main": "sync/mix.json"})
        self.assertEqual(backing["sync"], {"main": "sync/backing.json"})
        for name, first in (("sync/mix.json", 0.5), ("sync/backing.json", 1.0)):
            doc = json.loads(z.read(name))
            self.assertEqual(doc["points"][0], first)
            self.assertEqual(doc["recording"], name.split("/")[1].split(".")[0])
            self.assertEqual(m["entries"][name]["sha256"], hashlib.sha256(z.read(name)).hexdigest())
        src = backing["sources"][0]
        self.assertEqual(hashlib.sha256(z.read(src["path"])).hexdigest(), src["sha256"])
        self.validate_against_spec(pack)

    def test_full_band_pack_has_only_the_mix(self):
        p, out = self.job("23063")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pack = out / "Fake Artist - Song 23063 (full band).mpak"
        z = zipfile.ZipFile(pack)
        (mix,) = json.loads(z.read("manifest.json"))["recordings"]
        self.assertNotIn("stems", mix)
        self.assertEqual([s["type"] for s in mix["sources"]], ["file", "youtube"])
        self.assertEqual([n for n in z.namelist() if n.startswith("audio/")], [mix["sources"][0]["path"]])
        self.validate_against_spec(pack)

    def validate_against_spec(self, pack):
        node = shutil.which("node")
        cli = spec_cli() if node else None
        if not cli:
            self.skipTest("MusicPackSpec reference tool not available (pack content was still checked)")
        r = subprocess.run([node, str(cli), "validate", str(pack)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("warning", r.stderr)

    WITHOUT_STEMS = ["Fake Artist - Song 23063 (full band + backing).mpak", "Fake Artist - Song 23063 (full band).mpak",
                     "Fake Artist - Song 23063 (lite).mpak", "Fake Artist - Song 23063_synced.gp"]

    def test_no_separator_skips_the_stems(self):
        p, out = self.job("23063", STEMS_BIN=str(self.tmp / "missing"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("stems skipped: The stem separator is not installed.", p.stdout)
        self.assertEqual(self.names(out), self.WITHOUT_STEMS)

    def test_stems_turned_off_skips_them(self):
        p, out = self.job("23063", STEMS_ENABLED="0")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("stems skipped", p.stdout)
        self.assertEqual(self.names(out), self.WITHOUT_STEMS)

    def test_a_separator_that_does_not_start_skips_the_stems(self):
        p, out = self.job("23063", FAKE_STEMS_PROBE="fail")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("does not start", p.stdout)
        self.assertEqual(self.names(out), [*self.WITHOUT_STEMS, "work"], "the audio is kept so the stems can be retried")

    def test_a_gpu_that_fails_or_crashes_is_followed_by_the_cpu(self):
        for gpu in ("fail", "crash"):
            with self.subTest(gpu):
                p, out = self.job("23063", FAKE_STEMS_DEVICES="coreml,cpu", FAKE_STEMS_GPU=gpu)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("separating on the CPU instead", p.stdout)
                self.assertIn("Separating on cpu", p.stdout)
                self.assertTrue(list(out.glob("*(AI stems).mpak")))
                self.assertFalse((out / "work").exists())

    def test_the_cpu_setting_does_not_try_the_gpu(self):
        p, out = self.job("23063", FAKE_STEMS_DEVICES="coreml,cpu", FAKE_STEMS_GPU="fail", STEMS_DEVICE="cpu")
        self.assertIn("Separating on cpu", p.stdout)
        self.assertNotIn("instead", p.stdout)

    def test_an_ordinary_failure_is_not_run_again(self):
        p, out = self.job("888", FAKE_STEMS_DEVICES="coreml,cpu")
        self.assertNotIn("instead", p.stdout)
        self.assertIn("stems skipped", p.stdout)
        self.assertFalse((out / "work" / ".stems-tmp").exists(), "the separator's working files are not kept")

    def test_backing_is_the_one_without_the_default_track(self):
        p, out = self.job("999")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pack = out / "Fake Artist - Song 999 (full band + backing).mpak"
        backing = json.loads(zipfile.ZipFile(pack).read("manifest.json"))["recordings"][1]
        self.assertEqual(backing["sources"][1]["videoId"], "EEEEEEEEEEE")

    def test_no_backing_video_skips_that_pack(self):
        p, out = self.job("556")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("no backing video", p.stdout)
        self.assertEqual(self.names(out), ["Fake Artist - Song 556 (AI stems).mpak", "Fake Artist - Song 556 (full band).mpak", "Fake Artist - Song 556 (lite).mpak", "Fake Artist - Song 556_synced.gp"])

    def test_a_failed_separation_keeps_the_other_outputs(self):
        p, out = self.job("888")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("separation blew up (out of memory)", p.stdout, "the separator's last line names the cause")
        self.assertEqual(self.names(out), ["Fake Artist - Song 888 (full band + backing).mpak", "Fake Artist - Song 888 (full band).mpak", "Fake Artist - Song 888 (lite).mpak", "Fake Artist - Song 888_synced.gp", "work"])
        self.assertTrue((out / "work" / "resume.json").is_file(), "the audio is kept for a retry")

    def test_resume_separates_and_packs_again_from_the_kept_audio(self):
        p, out = self.job("888")
        self.assertIn("stems skipped", p.stdout)
        r = subprocess.run([sys.executable, str(APP / "mpak_job.py"), "--resume"], cwd=out, capture_output=True, text=True,
                           env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("[3/4]", r.stdout)
        self.assertIn("[4/4]", r.stdout)
        self.assertEqual(self.names(out), ["Fake Artist - Song 888 (AI stems).mpak", "Fake Artist - Song 888 (full band + backing).mpak", "Fake Artist - Song 888 (full band).mpak",
                                           "Fake Artist - Song 888 (lite).mpak",
                                           "Fake Artist - Song 888_synced.gp"], "the stems pack is added and the temp files are gone")
        m = json.loads(zipfile.ZipFile(out / "Fake Artist - Song 888 (AI stems).mpak").read("manifest.json"))
        self.assertEqual([s["id"] for s in m["recordings"][0]["stems"]], STEMS)

    def test_resume_without_the_kept_audio_says_so(self):
        out = self.tmp / "out"
        out.mkdir()
        r = subprocess.run([sys.executable, str(APP / "mpak_job.py"), "--resume"], cwd=out, capture_output=True, text=True,
                           env=self.env(), timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no longer there", r.stdout + r.stderr)

    def test_audio_failure_fails_the_job(self):
        p, out = self.job("777", GPSYNC_RETRY_PAUSE="0")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Audio download failed", p.stdout + p.stderr)
        self.assertEqual(list(out.glob("*.mpak")), [])

    def test_a_transient_download_failure_is_retried(self):
        p, out = self.job("778", GPSYNC_RETRY_PAUSE="0")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("trying again (2/3)", p.stdout)
        self.assertEqual(len(list(out.glob("*.mpak"))), 4)


class MpakJobRaw(Base):
    """Upstream's --raw output (audio, sync JSON, synced file) is what the packs are made from."""

    def raw_job(self, song, **extra):
        return self.job(song, GPSYNC_RETRY_PAUSE="0", **extra)

    def test_uses_upstreams_raw_output(self):
        p, out = self.raw_job("23063")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(sorted(x.name for x in out.iterdir()),
                         ["Fake Artist - Song 23063 (AI stems).mpak", "Fake Artist - Song 23063 (full band + backing).mpak", "Fake Artist - Song 23063 (full band).mpak",
                          "Fake Artist - Song 23063 (lite).mpak", "Fake Artist - Song 23063_synced.gp"])
        self.assertEqual((out / "Fake Artist - Song 23063_synced.gp").read_bytes(), b"PK\x03\x04synced-by-upstream")
        self.assertIn("[4/4]", p.stdout)
        self.assertNotIn("[1/5]", p.stdout, "upstream's own headings must not read as this job's progress")
        pack = out / "Fake Artist - Song 23063 (full band + backing).mpak"
        z = zipfile.ZipFile(pack)
        mix, backing = json.loads(z.read("manifest.json"))["recordings"]
        self.assertEqual(mix["sources"][1]["videoId"], "AAAAAAAAAAA")
        self.assertEqual(backing["sources"][1]["videoId"], "BBBBBBBBBBB")
        self.assertEqual(json.loads(z.read("sync/mix.json"))["points"][0], 0.5)
        self.assertEqual(json.loads(z.read("sync/backing.json"))["points"][0], 1.0)
        self.assertEqual(z.read(mix["sources"][0]["path"]), b"ID3fake-mp3-AAAAAAAAAAA", "the audio is the untrimmed raw file")

    def test_backing_is_the_one_without_the_default_track(self):
        p, out = self.raw_job("999")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pack = out / "Fake Artist - Song 999 (full band + backing).mpak"
        backing = json.loads(zipfile.ZipFile(pack).read("manifest.json"))["recordings"][1]
        self.assertEqual(backing["sources"][1]["videoId"], "EEEEEEEEEEE")
        self.assertEqual(backing["label"], "Backing (without Guitar)")

    def test_no_backing_video_skips_that_pack(self):
        p, out = self.raw_job("556")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(list(out.glob("*.mpak"))), 3)

    def test_no_audio_from_upstream_fails_the_job(self):
        p, out = self.raw_job("777")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Audio download failed", p.stdout + p.stderr)


class LitePack(Base):
    """`--lite`: the tab and every YouTube video with its own sync points, and no audio."""

    def lite(self, song):
        out = self.tmp / "out"
        out.mkdir(exist_ok=True)
        p = subprocess.run([sys.executable, str(APP / "mpak_job.py"), "--song", song, "--lite"], cwd=out,
                           capture_output=True, text=True, env=self.env(), timeout=60)
        return p, out

    def test_only_the_lite_pack_with_no_audio(self):
        p, out = self.lite("999")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pack = out / "Fake Artist - Song 999 (lite).mpak"
        self.assertEqual([x.name for x in out.iterdir()], [pack.name])
        self.assertNotIn("separator", p.stdout)
        self.assertIn("[2/2]", p.stdout)
        z = zipfile.ZipFile(pack)
        self.assertFalse([n for n in z.namelist() if n.startswith("audio/")])
        m = json.loads(z.read("manifest.json"))
        recs = m["recordings"]
        self.assertTrue(all([s["type"] for s in r["sources"]] == ["youtube"] for r in recs))
        self.assertEqual([r["sources"][0]["videoId"][0] for r in recs], list("AEBCD"), "the default track's backing comes first")
        self.assertEqual(len({r["label"] for r in recs}), len(recs))
        for r in recs:
            data = z.read(r["sync"]["main"])
            self.assertEqual(json.loads(data)["videoId"], r["sources"][0]["videoId"])
            self.assertEqual(m["entries"][r["sync"]["main"]]["sha256"], hashlib.sha256(data).hexdigest())
        MpakJob.validate_against_spec(self, pack)

    def test_solo_and_alternative_videos_have_their_own_points(self):
        import mpak_job
        categories = {"alternative": [{"videoId": "GGGGGGGGGGG", "points": [3.0]}],
                      "solo": [{"videoId": "FFFFFFFFFFF", "points": [2.0], "only": ["guitar"]}],
                      "backing": [{"videoId": "BBBBBBBBBBB", "points": [1.0]}]}
        videos = mpak_job.lite_videos(categories, {}, "AAAAAAAAAAA", 1)
        self.assertEqual([(v["role"], v["label"]) for v in videos],
                         [("backing", "Backing"), ("solo", "Solo (Guitar)"), ("alternate", "Alternative")])
        self.assertEqual([json.loads(v["sync"])["points"] for v in videos], [[1.0], [2.0], [3.0]])


class GpsyncRunner(Base):
    """gpsync.py's detached runner: result handling, and the sync lock being released mid-job."""

    def run_job(self, song, **extra):
        data = self.tmp / "data"
        job_id = f"{song}-abc123"
        (data / "jobs" / job_id / "out").mkdir(parents=True)
        job = {"id": job_id, "song": song, "status": "queued", "created": "2026-01-01T00:00:00Z"}
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(job))
        env = self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable, MPAK_JOB_TIMEOUT="120", **extra)
        proc = subprocess.Popen([sys.executable, str(APP / "gpsync.py"), "run", job_id], env=env)
        return data, job_id, proc

    def read(self, data, job_id):
        return json.loads((data / "jobs" / job_id / "job.json").read_text())

    def view(self, data, job_id, command="api-job", **extra):
        env = {**os.environ, "DATA_DIR": str(data), "PUBLIC_BASE_URL": "http://h", "v_id": job_id,
               "STEMS_BIN": str(FAKE_STEMS), "STEMS_ENABLED": "1", **extra}
        out = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), command], capture_output=True, text=True, env=env).stdout
        return out.split("\n\n", 1)[-1]

    BEST_FIRST = ["Fake Artist - Song 23063 (AI stems).mpak", "Fake Artist - Song 23063 (full band + backing).mpak",
                  "Fake Artist - Song 23063 (full band).mpak", "Fake Artist - Song 23063_synced.gp", "Fake Artist - Song 23063 (lite).mpak"]

    def test_done_and_lock_released_during_stem_wait(self):
        data, job_id, proc = self.run_job("23063", FAKE_STEMS_SECONDS="3")
        log = data / "jobs" / job_id / "log.txt"
        released = False
        for _ in range(200):
            if log.exists() and "[3/4]" in log.read_text():
                with open(data / "sync.lock", "a+") as f:
                    for _ in range(40):   # the runner looks for the request twice a second
                        if platform_compat.try_lock(f):
                            platform_compat.unlock(f)
                            released = proc.poll() is None
                            break
                        time.sleep(0.05)
                break
            time.sleep(0.05)
        proc.wait(timeout=60)
        self.assertTrue(released, "sync lock was still held while separating")
        job = self.read(data, job_id)
        self.assertEqual((job["status"], job["audio"]), ("done", True))
        self.assertEqual(job["name"], "Fake Artist - Song 23063")
        self.assertEqual(job["files"], self.BEST_FIRST, "every output, best first")
        self.assertEqual(job["file"], self.BEST_FIRST[0])

    def start_runner(self, data, song, job_id, **extra):
        (data / "jobs" / job_id / "out").mkdir(parents=True)
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(
            {"id": job_id, "song": song, "status": "queued", "created": "2026-01-01T00:00:00Z"}))
        env = self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable, **extra)
        return subprocess.Popen([sys.executable, str(APP / "gpsync.py"), "run", job_id], env=env)

    def test_separations_take_turns(self):
        data, events = self.tmp / "data", self.tmp / "events"
        slow = {"FAKE_STEMS_SECONDS": "2", "FAKE_STEMS_EVENTS": str(events)}
        runs = [self.start_runner(data, "23063", f"23063-aaaaa{i}", **slow) for i in range(2)]
        for p in runs:
            p.wait(timeout=60)
        self.assertEqual([line.split()[0] for line in events.read_text().splitlines()], ["start", "end", "start", "end"])
        logs = [(data / "jobs" / f"23063-aaaaa{i}" / "log.txt").read_text() for i in range(2)]
        self.assertEqual(sum("Waiting for another separation" in log for log in logs), 1)
        for i in range(2):
            self.assertIn("Fake Artist - Song 23063 (AI stems).mpak", self.read(data, f"23063-aaaaa{i}")["files"])

    def test_waiting_for_a_turn_does_not_count_toward_the_time_limit(self):
        data = self.tmp / "data"
        data.mkdir()
        with open(data / "separate.lock", "a+") as lock:
            self.assertTrue(platform_compat.try_lock(lock))
            p = self.start_runner(data, "23063", "23063-abc123", MPAK_JOB_TIMEOUT="8")
            log = data / "jobs" / "23063-abc123" / "log.txt"
            for _ in range(100):
                if log.exists() and "Waiting for another separation" in log.read_text():
                    break
                time.sleep(0.1)
            time.sleep(10)   # past the limit
            self.assertIsNone(p.poll(), log.read_text())
            platform_compat.unlock(lock)
        p.wait(timeout=30)
        job = self.read(data, "23063-abc123")
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertIn("Fake Artist - Song 23063 (AI stems).mpak", job["files"], log.read_text())
        self.assertFalse((data / "jobs" / "23063-abc123" / "waiting").exists())

    def test_job_view_lists_the_outputs_by_level(self):
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        v = json.loads(self.view(data, job_id))
        self.assertNotIn("kind", v)
        self.assertEqual([f["name"] for f in v["files"]], self.BEST_FIRST)
        self.assertNotIn("name=", v["files"][0]["file_url"])
        self.assertIn("name=Fake%20Artist%20-%20Song%2023063_synced.gp", v["files"][3]["file_url"])
        self.assertEqual([(o["level"], o["available"]) for o in v["outputs"]], [(1, True), (2, True), (3, True), (4, True), (5, True)])

    def test_job_shows_unavailable_stems_with_the_reason(self):
        data, job_id, proc = self.run_job("23063", STEMS_ENABLED="0")
        proc.wait(timeout=60)
        v = json.loads(self.view(data, job_id))
        self.assertEqual([(o["level"], o["available"]) for o in v["outputs"]], [(1, True), (2, True), (3, True), (4, True), (5, False)])
        self.assertIn("Stems are turned off", v["outputs"][4]["reason"])
        page = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}")
        self.assertRegex(page, r'<h3>Level 2<span class="kind">GP &middot; [\d.]+ KB</span></h3>')
        self.assertNotIn('aria-label="Download MPAK with AI Stems"', page, "an output that was not made has no download button")
        self.assertLess(page.index("MPAK with Full Band + Backing"), page.index("MPAK with AI Stems"), "listed in level order")
        self.assertIn("Stems are turned off", page)
        self.assertIn('aria-label="Make Level 5"', page, "stems are on now, so they can be made")
        off = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}", STEMS_ENABLED="0")
        self.assertIn("disabled>Not made</button>", off)
        self.assertNotIn("Not made:", off)

    def test_a_failed_job_page_offers_retry_and_a_good_one_does_not(self):
        data, job_id, proc = self.run_job("777", GPSYNC_RETRY_PAUSE="0")
        proc.wait(timeout=60)
        page = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}")
        self.assertIn('action="/get"', page)
        self.assertIn('name="song" value="777"', page)
        self.assertIn(f'name="retry" value="{job_id}"', page)
        self.assertIn(">Retry<", page)
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        self.assertNotIn(">Retry<", self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}"))

    def test_retry_stems_on_a_done_job_whose_separation_failed(self):
        data, job_id, proc = self.run_job("888")
        proc.wait(timeout=60)
        env = {**os.environ, "DATA_DIR": str(data), "PUBLIC_BASE_URL": "http://h"}
        v = json.loads(self.view(data, job_id))
        self.assertEqual((v["status"], v["can_retry_stems"], [(o["level"], o["available"]) for o in v["outputs"]]),
                         ("done", True, [(1, True), (2, True), (3, True), (4, True), (5, False)]))
        self.assertIn("out of memory", v["outputs"][4]["reason"])
        page = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}")
        self.assertIn('aria-label="Make Level 5"', page)
        self.assertIn(f'name="id" value="{job_id}"', page)
        # Retry: the detached runner finishes the job again with the stems pack added.
        run = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), "api-retry-stems"], capture_output=True, text=True,
                             env={**env, "v_id": job_id, "UPSTREAM_PYTHON": sys.executable, "STEMS_BIN": str(FAKE_STEMS)})
        self.assertIn("202", run.stdout.split("\n\n")[0], run.stdout + run.stderr)
        for _ in range(300):
            job = self.read(data, job_id)
            if job["status"] == "done":
                break
            time.sleep(0.1)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["files"], ["Fake Artist - Song 888 (AI stems).mpak", "Fake Artist - Song 888 (full band + backing).mpak", "Fake Artist - Song 888 (full band).mpak", "Fake Artist - Song 888_synced.gp", "Fake Artist - Song 888 (lite).mpak"])
        v = json.loads(self.view(data, job_id))
        self.assertEqual([(o["level"], o["available"]) for o in v["outputs"]], [(1, True), (2, True), (3, True), (4, True), (5, True)])
        self.assertFalse(v["can_retry_stems"])
        self.assertNotIn('action="/make"', self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}"))

    def test_no_retry_when_stems_are_off_or_the_job_is_not_done(self):
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        self.assertFalse(json.loads(self.view(data, job_id))["can_retry_stems"], "a job with stems has nothing to retry")
        out = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), "api-retry-stems"], capture_output=True, text=True,
                             env={**os.environ, "DATA_DIR": str(data), "v_id": job_id})
        self.assertIn("409", out.stdout.split("\n\n")[0])

    def test_a_lite_job_does_not_wait_for_the_lock_and_never_serves_a_full_request(self):
        data = self.tmp / "data"
        data.mkdir()
        with open(data / "sync.lock", "a+") as lock:
            self.assertTrue(platform_compat.try_lock(lock))
            job_id = "23063-abc123"
            (data / "jobs" / job_id / "out").mkdir(parents=True)
            (data / "jobs" / job_id / "job.json").write_text(json.dumps(
                {"id": job_id, "song": "23063", "status": "queued", "created": "2026-01-01T00:00:00Z", "lite": True}))
            subprocess.run([sys.executable, str(APP / "gpsync.py"), "run", job_id], timeout=60, check=True,
                           env=self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable))
        job = self.read(data, job_id)
        self.assertEqual((job["status"], job["files"]), ("done", ["Fake Artist - Song 23063 (lite).mpak"]), job.get("error"))
        v = json.loads(self.view(data, job_id))
        self.assertEqual((v["lite"], v["steps"], [o["level"] for o in v["outputs"] if o["available"]]), (True, 2, [1]))
        page = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}")
        self.assertIn(">Download</button>", page)
        self.assertNotIn(">Full download<", page)
        self.assertRegex(page, r"MPAK with YouTube Only &middot; [\d.]+ (KB|MB|GB)<", "each file shows its size")
        self.assertIn("MPAK with AI Stems", page, "the other outputs are listed too")
        self.assertNotIn("skipped in a Level 1 download", page, "the button says it")
        self.assertNotIn('aria-label="Download MPAK with AI Stems"', page)
        # A full request starts a job of its own; a lite one gets this job.
        env = {"UPSTREAM_PYTHON": sys.executable, "UPSTREAM_DIR": str(FAKE_UP)}
        with open(data / "sync.lock", "a+") as lock:
            self.assertTrue(platform_compat.try_lock(lock))
            code = ("import gpsync,json; v=gpsync.code_version(); j=gpsync.read_job('%s'); j['code']=v; gpsync.write_job(j); "
                    "gpsync.spawn_runner=lambda *a: None; "
                    "print(gpsync.create_job('23063', lite=True)[1], gpsync.create_job('23063')[1])" % job_id)
            p = subprocess.run([sys.executable, "-c", code], cwd=APP, capture_output=True, text=True,
                               env=self.env(DATA_DIR=str(data), **env))
        self.assertEqual(p.stdout.strip(), "False True", p.stderr)

    def test_lite_is_added_to_a_finished_full_job_that_lacks_it(self):
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        job = self.read(data, job_id)
        lite = "Fake Artist - Song 23063 (lite).mpak"
        (data / "jobs" / job_id / "out" / lite).unlink()   # as left by a version from before there were lite packs
        job.update(code="older", files=[n for n in job["files"] if n != lite])
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(job))
        env = self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable, UPSTREAM_DIR=str(FAKE_UP))

        def request(extra=""):
            code = ("import gpsync; gpsync.spawn_runner=lambda *a: None; " + extra +
                    "j, created = gpsync.create_job('23063', lite=True); print(j['id'], created)")
            p = subprocess.run([sys.executable, "-c", code], cwd=APP, capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout.split()

        self.assertEqual(request(), [job_id, "True"])
        running = json.loads(self.view(data, job_id))
        self.assertEqual((running["status"], running["steps"]), ("running", 2))
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "lite", job_id], env=env, timeout=60, check=True)
        after = self.read(data, job_id)
        self.assertEqual((after["status"], after["files"]), ("done", self.BEST_FIRST), self.view(data, job_id))
        self.assertEqual((after["started"], after["finished"]), (job["started"], job["finished"]))
        self.assertEqual(request(), [job_id, "False"], "asking again gets the same listing, with nothing to do")
        self.assertEqual([p.name for p in (data / "jobs").iterdir()], [job_id])
        # A restart in the middle leaves the job done, with the files it had.
        request("j = gpsync.read_job('%s'); del j['lite_code']; gpsync.write_job(j); " % job_id)
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "recover"], env=env, timeout=60, check=True)
        self.assertEqual(self.read(data, job_id)["status"], "done")

    def test_a_running_job_offers_no_files(self):
        data, job_id, proc = self.run_job("23063", FAKE_STEMS_SECONDS="3")
        log = data / "jobs" / job_id / "log.txt"
        for _ in range(200):
            if log.exists() and "[3/4]" in log.read_text():
                break
            time.sleep(0.05)
        page = self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}")
        name = "Fake Artist - Song 23063 (lite).mpak"
        self.assertEqual(self.read(data, job_id)["status"], "running")
        self.assertNotIn('aria-label="Download', page)
        env = {**os.environ, "DATA_DIR": str(data), "v_id": job_id, "v_name": name}
        out = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), "api-file"], capture_output=True, env=env).stdout
        self.assertIn(b"no file available", out)
        proc.wait(timeout=60)

    def test_a_done_job_without_a_lite_pack_offers_to_make_it(self):
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        job = self.read(data, job_id)
        job["files"] = [n for n in job["files"] if "(lite)" not in n]
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(job))
        self.assertIn('aria-label="Make Level 1"', self.view(data, job_id, "job", QUERY_STRING=f"id={job_id}"))

    def make(self, song, remove, output, **extra):
        """A done job that lacks the files with the `remove` markers, then asked to make `output`; its runner is run here."""
        data, job_id, proc = self.run_job(song)
        proc.wait(timeout=60)
        job = self.read(data, job_id)
        for name in [n for n in job["files"] if any(m in n for m in remove)]:
            (data / "jobs" / job_id / "out" / name).unlink()
            job["files"].remove(name)
        job["file"] = job["files"][0]
        (data / "jobs" / job_id / "job.json").write_text(json.dumps(job))
        shutil.rmtree(data / "jobs" / job_id / "out" / "work", ignore_errors=True)
        env = self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable, UPSTREAM_DIR=str(FAKE_UP), **extra)
        code = f"import gpsync; gpsync.spawn_runner=lambda *a: print(a[0]); print(gpsync.make_output('{job_id}', {output}))"
        p = subprocess.run([sys.executable, "-c", code], cwd=APP, capture_output=True, text=True, env=env, timeout=60)
        runner, err = p.stdout.split()
        self.assertEqual((runner, err), ("add", "None"), p.stderr)
        self.assertEqual(self.read(data, job_id)["status"], "queued")
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "add", job_id], env=env, timeout=60, check=True)
        after = self.read(data, job_id)
        self.assertEqual((after["status"], after["started"], after["finished"]), ("done", job["started"], job["finished"]))
        self.assertFalse((data / "jobs" / job_id / "out" / "work-add").exists())
        self.assertNotIn("adding", after)
        return data, job_id, after

    def test_a_missing_level_is_added_to_a_finished_job(self):
        data, job_id, job = self.make("23063", ["(full band).mpak", "(AI stems).mpak", "_synced.gp"], 3)
        # The other missing files that the run makes come along; stems only when asked for, with the audio kept for them.
        self.assertEqual(job["files"], self.BEST_FIRST[1:])
        self.assertTrue((data / "jobs" / job_id / "out" / "work" / "resume.json").is_file())
        self.assertTrue(json.loads(self.view(data, job_id))["can_retry_stems"])

    def test_missing_stems_without_kept_audio_are_downloaded_again(self):
        data, job_id, job = self.make("23063", ["(AI stems).mpak"], 5)
        self.assertEqual(job["files"], self.BEST_FIRST)
        self.assertFalse((data / "jobs" / job_id / "out" / "work").exists())

    def test_a_level_that_still_cannot_be_made_says_why(self):
        data, job_id, job = self.make("556", [], 4)
        v = json.loads(self.view(data, job_id))
        level4 = v["outputs"][3]
        self.assertEqual((level4["available"], level4["can_make"]), (False, True))
        self.assertIn("no backing video", level4["reason"])

    def test_a_job_that_skips_stems_never_serves_a_request_for_them(self):
        data, job_id, proc = self.run_job("23063")
        proc.wait(timeout=60)
        env = self.env(DATA_DIR=str(data), UPSTREAM_PYTHON=sys.executable, UPSTREAM_DIR=str(FAKE_UP))
        code = ("import gpsync; gpsync.spawn_runner=lambda *a: None; "
                "j, _ = gpsync.create_job('23063', force=True, no_stems=True); print(j['id']); "
                "print(gpsync.create_job('23063', no_stems=True)[0]['id']); print(gpsync.create_job('23063')[0]['id'])")
        p = subprocess.run([sys.executable, "-c", code], cwd=APP, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        skipping, again, full = p.stdout.split()
        self.assertEqual(again, skipping)
        self.assertNotEqual(full, skipping)
        subprocess.run([sys.executable, str(APP / "gpsync.py"), "run", skipping], env=env, timeout=60, check=True)
        job = self.read(data, skipping)
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertFalse([n for n in job["files"] if "(AI stems)" in n])

    def test_failed_job_reports_last_log_line(self):
        data, job_id, proc = self.run_job("777", GPSYNC_RETRY_PAUSE="0")
        proc.wait(timeout=60)
        job = self.read(data, job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Audio download failed", job["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
