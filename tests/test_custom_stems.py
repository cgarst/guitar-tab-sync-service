#!/usr/bin/env python3
"""Offline tests for supplied stems: python3 tests/test_custom_stems.py
The end-to-end tests make synthetic stems whose place in the song is known, run the server, and read the pack. They need
NumPy and an ffmpeg with an MP3 encoder, and are skipped without them."""
import json, os, shutil, socket, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.request, zipfile
from pathlib import Path
from urllib.parse import quote, urlencode

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT / "tests"))
import custom_stems  # noqa: E402
import mpak  # noqa: E402
import mpak_job  # noqa: E402
try:
    import numpy as np
except ImportError:
    np = None

RATE, LENGTH = 22050, 100
NAMES = ("drums", "bass", "guitar", "vocals")
LEAD = 4.7        # the stems start this long before the song
EARLY = 0.035     # the guitar's file runs this much ahead of the other stems
CUT = 0.25        # of the silence before the first note, 0.3 s into the stems, all but a margin is cut
POINTS = [round(1.0 + 2.0 * i, 3) for i in range(40)]


class Request(unittest.TestCase):
    def test_youtube_addresses(self):
        for address in ("https://www.youtube.com/watch?v=dkeQqy_1Jks", "http://youtube.com/watch?t=3&v=dkeQqy_1Jks",
                        "https://youtu.be/dkeQqy_1Jks?si=x", "youtu.be/dkeQqy_1Jks",
                        "https://music.youtube.com/watch?v=dkeQqy_1Jks", "https://www.youtube.com/shorts/dkeQqy_1Jks"):
            self.assertEqual(custom_stems.youtube_id(address), "dkeQqy_1Jks", address)
        for address in ("https://example.com/watch?v=dkeQqy_1Jks", "file:///etc/passwd", "https://youtube.com/watch?v=short",
                        "https://youtube.com.example.com/watch?v=dkeQqy_1Jks", "ftp://youtu.be/dkeQqy_1Jks", "[", ""):
            self.assertIsNone(custom_stems.youtube_id(address), address)

    def test_lines(self):
        found = custom_stems.parse_request(
            "https://youtu.be/dkeQqy_1Jks\n\n Guitar 2: https://www.youtube.com/watch?v=IXMB4a8IZYE\n"
            "bass = youtu.be/iYRYaHObYnc\nupload:0123456789ab\n")
        self.assertEqual(found, [{"given": None, "video": "dkeQqy_1Jks"}, {"given": "Guitar 2", "video": "IXMB4a8IZYE"},
                                 {"given": "bass", "video": "iYRYaHObYnc"}, {"given": None, "upload": "0123456789ab"}])
        for bad in ("", "https://example.com/a.mp3", "upload:../../x", "youtu.be/dkeQqy_1Jks\nhttps://youtu.be/dkeQqy_1Jks",
                    "\n".join(f"upload:{i:012x}" for i in range(custom_stems.MAX_STEMS + 1))):
            with self.assertRaises(custom_stems.RequestError, msg=bad):
                custom_stems.parse_request(bad)

    def test_instruments(self):
        song = ("The Shattered Fortress", "Dream Theater")
        for word, instrument in (("Drums", "drums"), ("Keyboard", "keys"), ("Guitar", "guitar"), ("Bass", "bass"),
                                 ("Vocals", "vocals")):
            title = f"Dream Theater- The Shattered Fortress {word} Only / Isolated Track / Somebody"
            self.assertEqual(custom_stems.identify(None, title, song), (instrument, None), title)
        self.assertEqual(custom_stems.identify(None, "All About That Bass_vocals", ("All About That Bass",)), ("vocals", None))
        self.assertEqual(custom_stems.identify(None, "drum and bass"), (None, None))
        self.assertEqual(custom_stems.identify(None, "Bassoon"), (None, None))
        self.assertEqual(custom_stems.identify("guitar 2", "whatever"), ("guitar", "Guitar 2"))
        self.assertEqual(custom_stems.identify("Cowbell", "drums"), ("other", "Cowbell"))
        self.assertEqual(custom_stems.named([("guitar", None), ("guitar", None), ("other", "Mix")]),
                         [("guitar", "guitar", "Guitar"), ("guitar-2", "guitar", "Guitar 2"), ("mix-2", "other", "Mix")])

    def test_drum_pieces_are_combined(self):
        def stem(name):
            instrument, label = custom_stems.identify(None, name)
            return {"name": name, "instrument": instrument, "label": label, "piece": custom_stems.is_piece(None, name)}

        def groups(*files):
            return [[s["name"] for s in g] for g in custom_stems.combined([stem(f) for f in files])]

        self.assertEqual(groups("Bass", "Cymbals", "Kick", "Snare", "Toms", "Drums", "Vocals"),
                         [["Bass"], ["Cymbals", "Kick", "Snare", "Toms", "Drums"], ["Vocals"]])
        self.assertEqual(groups("Drums", "Percussion"), [["Drums"], ["Percussion"]])
        self.assertEqual(groups("Kick", "Bass"), [["Kick"], ["Bass"]])
        self.assertFalse(custom_stems.is_piece(None, "Snare Song drums", ("Snare Song",)))


def ffmpeg_makes_mp3():
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    except OSError:
        return False
    return "libmp3lame" in r.stdout


def instrument(seed, frequency):
    """Notes at uneven times: each a tone with a noisy attack, so that no two instruments or stretches are alike."""
    rng = np.random.default_rng(seed)
    out = np.zeros(RATE * LENGTH)
    t = 0.3
    while t < LENGTH - 1:
        n = int(RATE * 0.25)
        envelope = np.exp(-np.arange(n) / (RATE * 0.05))
        pitch = frequency * 2 ** (rng.integers(0, 12) / 12)
        note = 0.5 * np.sin(2 * np.pi * pitch * np.arange(n) / RATE) + 0.5 * rng.standard_normal(n) * envelope
        start = int(t * RATE)
        out[start:start + n] += 0.2 * note * envelope
        t += rng.uniform(0.15, 0.6)
    return out


def save(path, audio):
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "-", str(path)],
                   input=pcm, check=True)


def from_(audio, seconds):
    """`audio` from `seconds` on; silence before it when negative."""
    n = int(round(seconds * RATE))
    return audio[n:] if n >= 0 else np.concatenate([np.zeros(-n), audio])


class StartShift(unittest.TestCase):
    def test_no_bar_is_left_before_the_stems_begin(self):
        for first in (-0.0003, -0.001, -0.0014, -0.002, -4.7):
            pad = mpak_job.start_shift(first, first, 0.0)
            self.assertGreaterEqual(round(first + pad, 4), 0, first)
            self.assertLess(first + pad, 0.001, first)


@unittest.skipUnless(np is not None, "needs NumPy")
class Balance(unittest.TestCase):
    def setUp(self):
        import align, balance  # noqa: E401
        self.balance, rate = balance, align.ANALYSIS_RATE
        random = np.random.default_rng(1)
        self.parts = []
        for low, high, beat in ((60, 250, 0.5), (200, 1200, 0.7), (900, 3500, 1.1)):
            spectrum = np.fft.rfft(random.standard_normal(rate * 90))
            hz = np.fft.rfftfreq(rate * 90, 1 / rate)
            spectrum[(hz < low) | (hz > high)] = 0
            hits = np.exp(-6 * (np.arange(rate * 90) / rate % beat))
            part = np.fft.irfft(spectrum) * hits
            self.parts.append((0.1 * part / part.std()).astype(np.float32))

    def mix(self, *db):
        return sum(part * 10 ** (d / 20) for part, d in zip(self.parts, db))

    def test_stems_are_turned_down_to_the_balance_of_the_mix(self):
        found = self.balance.levels(self.mix(0, -6, -10), self.parts, lambda t: t)
        for got, want in zip(self.balance.changes(found), (0, -6, -10)):
            self.assertAlmostEqual(got, want, delta=1.0)

    def test_sound_that_goes_on_after_the_stems_end_does_not_count(self):
        mix, rate = self.mix(0, -6, -10), len(self.parts[0]) // 90
        stems = [part.copy() for part in self.parts]
        for part in stems:
            part[-5 * rate:] *= 0.001   # all but silent, while the song's own audio rings on
        found = self.balance.levels(mix, stems, lambda t: t)
        self.assertIsNotNone(found)
        for got, want in zip(self.balance.changes(found), (0, -6, -10)):
            self.assertAlmostEqual(got, want, delta=1.0)

    def test_stems_that_do_not_add_up_to_the_song_are_left_alone(self):
        self.assertIsNone(self.balance.levels(self.mix(0, 0, 0), self.parts[:2], lambda t: t))

    def test_changes(self):
        self.assertEqual(self.balance.changes([3.0, 3.4, 2.8]), [0.0, 0.0, 0.0], "close enough already")
        self.assertEqual(self.balance.changes([10.0, None, 4.0, 2.0]), [0.0, -6.0, -6.0, -8.0])
        self.assertEqual(self.balance.changes([5.0, None]), [0.0, 0.0], "too few to compare")


@unittest.skipUnless(np is not None and ffmpeg_makes_mp3(), "needs NumPy and ffmpeg with libmp3lame")
class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.parts = {name: instrument(i, f) for i, (name, f) in enumerate(zip(NAMES, (900, 110, 330, 520)))}
        # A downloader that "downloads" a video from files made here.
        upstream = cls.tmp / "upstream"
        shutil.copytree(ROOT / "tests" / "fake_upstream", upstream)
        with open(upstream / "sync.py", "a") as f:
            f.write("\n\ndef download_youtube_audio(video_id, path, trim_start=0.0):\n    import os, shutil\n"
                    "    shutil.copy(os.path.join(os.environ['FAKE_VIDEOS'], video_id + '.mp3'), path)\n")
        cls.videos = cls.tmp / "videos"
        cls.videos.mkdir()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        cls.base = f"http://127.0.0.1:{port}"
        cls.data = cls.tmp / "data"
        env = {**os.environ, "DATA_DIR": str(cls.data), "UPSTREAM_DIR": str(upstream), "UPSTREAM_PYTHON": sys.executable,
               "PORT": str(port), "HOST": "127.0.0.1", "AUTH_TOKEN": "", "FAKE_VIDEOS": str(cls.videos),
               "GPSYNC_DESKTOP": "", "GPSYNC_ANDROID": "", "YOUTUBE_PROXY_URL": "", "PYTHONDONTWRITEBYTECODE": "1"}
        cls.server = subprocess.Popen([sys.executable, str(APP / "server.py")], env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.server.wait)
        cls.addClassCleanup(cls.server.kill)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/healthz", timeout=1)
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("the server did not start")

    def done_job(self, job_id, song_from):
        """A finished job whose full band pack holds the song: the four instruments from `song_from` seconds of the stems."""
        out = self.data / "jobs" / job_id / "out"
        out.mkdir(parents=True)
        made = Path(tempfile.mkdtemp(dir=self.tmp))
        gp, mix = made / "Fake Artist - Song.gp", made / "Fake Artist - Song.mp3"
        with zipfile.ZipFile(gp, "w") as z:
            z.writestr("Content/score.gpif", "<GPIF/>")
        save(mix, from_(sum(self.parts.values()), song_from))
        sync = mpak.json_bytes(mpak.build_sync(POINTS, "AAAAAAAAAAA", 1))
        manifest = mpak.build_manifest(title="Song", artist="Fake Artist", score_path=gp, mix_path=mix, stems=[],
                                       video_id="AAAAAAAAAAA", sync_bytes=sync)
        name = "Fake Artist - Song (full band).mpak"
        mpak.write_mpak(out / name, manifest, sync, gp, mix, [])
        (self.data / "jobs" / job_id / "job.json").write_text(json.dumps(
            {"id": job_id, "song": "1", "status": "done", "created": "2026-01-01T00:00:00Z", "file": name, "files": [name]}))
        return out

    def call(self, path, data=None, **params):
        url = self.base + path + ("?" + urlencode(params) if params else "")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, method="GET" if data is None else "POST",
                                        headers={"Content-Type": "application/octet-stream"}), timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def upload(self, job_id, name, audio):
        path = Path(tempfile.mkdtemp(dir=self.tmp)) / name
        save(path, audio)
        status, body = self.call("/api/job/stem-upload", path.read_bytes(), id=job_id, name=name)
        self.assertEqual(status, 201, body)
        return json.loads(body)["upload"]

    def add(self, job_id, lines, **options):
        form = urlencode({"stems": "\n".join(lines), **options}).encode()
        request = urllib.request.Request(f"{self.base}/api/job/custom-stems?id={job_id}", data=form,
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(request, timeout=30) as r:
            self.assertEqual(r.status, 202)
        deadline = time.time() + 180
        while time.time() < deadline:
            job = json.loads(self.call("/api/job", id=job_id, log=1)[1])
            if job["status"] == "done":
                return job
            time.sleep(0.5)
        self.fail("the job did not end")

    def stem_audio(self, pack, name):
        path = self.tmp / "read.mp3"
        with zipfile.ZipFile(pack) as z:
            path.write_bytes(z.read(name))
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        return np.frombuffer(raw, np.float32)

    def lag(self, got, want):
        """Seconds that `got` runs behind `want`."""
        n = 1 << 23
        c = np.fft.irfft(np.fft.rfft(got[:RATE * 60], n) * np.conj(np.fft.rfft(want[:RATE * 60], n)), n)
        i = int(np.argmax(c))
        return (i if i < n // 2 else i - n) / RATE

    def test_files_and_a_video_are_aligned_and_packed(self):
        out = self.done_job("1-aaaaaa", LEAD)
        full_band = (out / "Fake Artist - Song (full band).mpak").read_bytes()
        save(self.videos / "dkeQqy_1Jks.mp3", self.parts["drums"])
        lines = ["drums: https://youtu.be/dkeQqy_1Jks",
                 self.upload("1-aaaaaa", "Song Bass.flac", self.parts["bass"]),
                 self.upload("1-aaaaaa", "Song Guitar.mp3", from_(self.parts["guitar"], EARLY)),
                 self.upload("1-aaaaaa", "Song Vocals.m4a", self.parts["vocals"])]
        job = self.add("1-aaaaaa", lines)
        self.assertNotIn("custom_stems_error", job, job["log"])
        pack = out / "Fake Artist - Song (custom stems).mpak"
        self.assertEqual(job["custom_stems"]["name"], pack.name)
        self.assertEqual(job["file"], "Fake Artist - Song (full band).mpak", "the main file stays")
        self.assertEqual((out / job["file"]).read_bytes(), full_band)
        self.assertEqual(sorted(p.name for p in out.iterdir()), [pack.name, job["file"]], "working files are removed")
        self.assertEqual(list((out.parent / "uploads").iterdir()), [], "uploads are removed")
        with zipfile.ZipFile(pack) as z:
            m = json.loads(z.read("manifest.json"))
            points = json.loads(z.read("sync/stems.json"))["points"]
            self.assertEqual(sorted(z.namelist()),
                             sorted(["manifest.json", "sync/stems.json", m["scores"][0]["path"],
                                     *(f"audio/stem-{n}.m4a" for n in NAMES)]),
                             "no full mix")
        self.assertEqual(list(m["entries"]), ["sync/stems.json"])
        self.assertNotIn("youtube", json.dumps(m["recordings"]))
        self.assertEqual([(r["id"], r["role"]) for r in m["recordings"]],
                         [("drums", "stem"), ("bass", "stem"), ("guitar", "stem"), ("vocals", "stem")])
        self.assertEqual(m["recordings"][0]["sync"], {"main": "sync/stems.json"})
        self.assertEqual([r.get("syncFrom") for r in m["recordings"][1:]], ["drums"] * 3)
        self.assertLess(max(abs(p - t - LEAD + CUT) for p, t in zip(points, POINTS)), 0.015, job["log"])
        self.assertEqual({r["sources"][0]["mime"] for r in m["recordings"]}, {"audio/mp4"})
        for name in NAMES:
            got = self.stem_audio(pack, f"audio/stem-{name}.m4a")
            self.assertLess(abs(self.lag(got, from_(self.parts[name], CUT))), 0.008, f"{name}\n{job['log']}")
        self.assertIn("Guitar: 3", job["log"])   # it was early by about 35 ms, and was moved
        from test_mpak import MpakJob
        MpakJob.validate_against_spec(self, pack)

    def test_a_loud_stem_is_turned_down_to_its_level_in_the_song(self):
        out = self.done_job("8-aaaaaa", LEAD)
        files = {**self.parts, "bass": 2 * self.parts["bass"]}
        job = self.add("8-aaaaaa", [self.upload("8-aaaaaa", f"{name}.flac", files[name]) for name in NAMES])
        self.assertNotIn("custom_stems_error", job, job["log"])
        self.assertIn("Stem volumes, to match the song", job["log"])
        pack = out / job["custom_stems"]["name"]
        for name in ("drums", "bass"):
            got = self.stem_audio(pack, f"audio/stem-{name}.m4a")
            ratio = np.std(got) / np.std(from_(self.parts[name], CUT))
            self.assertAlmostEqual(20 * np.log10(ratio), 0.0, delta=1.0, msg=f"{name}\n{job['log']}")

    def test_volumes_are_kept_when_not_matching(self):
        out = self.done_job("9-aaaaaa", LEAD)
        files = {**self.parts, "bass": 2 * self.parts["bass"]}
        lines = [self.upload("9-aaaaaa", f"{name}.flac", files[name]) for name in NAMES]
        job = self.add("9-aaaaaa", lines, match_volumes="false")
        self.assertNotIn("custom_stems_error", job, job["log"])
        self.assertIn("Stem volumes: unchanged, as asked", job["log"])
        got = self.stem_audio(out / job["custom_stems"]["name"], "audio/stem-bass.m4a")
        ratio = np.std(got) / np.std(from_(self.parts["bass"], CUT))
        self.assertAlmostEqual(20 * np.log10(ratio), 6.0, delta=1.0, msg=job["log"])
        status, page = self.call("/custom", id="9-aaaaaa")
        self.assertIn(b'name="match_volumes" value="true" checked', page)

    def test_a_stem_that_drifts_out_of_step_part_way_is_moved_in_stretches(self):
        out = self.done_job("6-aaaaaa", LEAD)
        guitar, half = self.parts["guitar"], len(self.parts["guitar"]) // 2
        # The guitar runs 35 ms ahead of the others in the first half, and 85 ms ahead in the second.
        uneven = np.concatenate([from_(guitar, EARLY)[:half], from_(guitar, 0.085)[half:]])
        files = {**self.parts, "guitar": uneven}
        job = self.add("6-aaaaaa", [self.upload("6-aaaaaa", f"{name}.flac", files[name]) for name in NAMES])
        self.assertNotIn("custom_stems_error", job, job["log"])
        self.assertIn("changes along the song", job["log"])
        got = self.stem_audio(out / job["custom_stems"]["name"], "audio/stem-guitar.m4a")
        for first, last in ((0, 40), (60, 95)):
            piece = slice(first * RATE, last * RATE)
            self.assertLess(abs(self.lag(got[piece], from_(guitar, CUT)[piece])), 0.008, f"{first} s\n{job['log']}")

    def test_silence_before_the_song_is_cut(self):
        out = self.done_job("7-aaaaaa", 1.0)   # the song's audio starts 1 s into the parts, and 4 s into the stems
        files = {name: from_(self.parts[name], -3.0) for name in NAMES}
        hum = 10 ** (-48 / 20) * 2 ** 0.5 * np.sin(2 * np.pi * 200 * np.arange(RATE * 3) / RATE)
        files["vocals"][:len(hum)] += hum   # nearly silent, so it is cut like silence
        job = self.add("7-aaaaaa", [self.upload("7-aaaaaa", f"{name}.flac", files[name]) for name in NAMES])
        self.assertNotIn("custom_stems_error", job, job["log"])
        self.assertIn("Cutting 3.2", job["log"])   # as far as the first note, 3.3 s in, less the margin
        pack = out / job["custom_stems"]["name"]
        with zipfile.ZipFile(pack) as z:
            points = json.loads(z.read("sync/stems.json"))["points"]
        self.assertLess(max(abs(p - (t + 4.0 - 3.25)) for p, t in zip(points, POINTS)), 0.015, job["log"])
        got = self.stem_audio(pack, "audio/stem-drums.m4a")
        self.assertLess(abs(self.lag(got, from_(self.parts["drums"], 0.25))), 0.008, job["log"])

    def test_stems_that_start_after_the_song_are_padded(self):
        out = self.done_job("2-aaaaaa", -3.0)   # three seconds of silence before the stems' start
        job = self.add("2-aaaaaa", [self.upload("2-aaaaaa", f"{name}.mp3", self.parts[name]) for name in NAMES])
        self.assertNotIn("custom_stems_error", job, job["log"])
        with zipfile.ZipFile(out / job["custom_stems"]["name"]) as z:
            points = json.loads(z.read("sync/stems.json"))["points"]
        # The first bar, 1 s into the song, is 2 s before the stems: they get 2 s of silence, and it falls at 0.
        self.assertAlmostEqual(points[0], 0.0, delta=0.015)
        self.assertLess(max(abs(p - (t - 1.0)) for p, t in zip(points, POINTS)), 0.015, job["log"])
        got = self.stem_audio(out / job["custom_stems"]["name"], "audio/stem-drums.m4a")
        self.assertAlmostEqual(self.lag(got, self.parts["drums"]), 2.0, delta=0.008)

    def test_drum_pieces_become_one_stem(self):
        out = self.done_job("5-aaaaaa", LEAD)
        half = len(self.parts["drums"]) // 2
        kick, snare = self.parts["drums"].copy(), self.parts["drums"].copy()
        kick[half:], snare[:half] = 0, 0
        lines = [self.upload("5-aaaaaa", "Kick.flac", kick), self.upload("5-aaaaaa", "Snare.flac", snare),
                 *(self.upload("5-aaaaaa", f"{name}.flac", self.parts[name]) for name in NAMES[1:])]
        job = self.add("5-aaaaaa", lines)
        self.assertNotIn("custom_stems_error", job, job["log"])
        pack = out / job["custom_stems"]["name"]
        with zipfile.ZipFile(pack) as z:
            m = json.loads(z.read("manifest.json"))
        self.assertEqual([r["id"] for r in m["recordings"]], list(NAMES))
        got = self.stem_audio(pack, "audio/stem-drums.m4a")
        for piece, start in ((kick, 0), (snare, half)):
            self.assertLess(abs(self.lag(got[start:], from_(piece, CUT)[start:])), 0.008, job["log"])

    def test_failures_leave_the_job_as_it_was(self):
        out = self.done_job("3-aaaaaa", LEAD)
        before = sorted(p.name for p in out.iterdir())
        job = self.add("3-aaaaaa", [self.upload("3-aaaaaa", "take one.mp3", self.parts["bass"])])
        self.assertIn("Could not tell the instrument of: take one.mp3", job["custom_stems_error"])
        job = self.add("3-aaaaaa", [self.upload("3-aaaaaa", "drums.mp3", instrument(99, 700))])
        self.assertIn("could not be aligned", job["custom_stems_error"], job["log"])
        playlist = b"#EXTM3U\n#EXTINF:1,\n/etc/hostname\n"
        status, body = self.call("/api/job/stem-upload", playlist, id="3-aaaaaa", name="drums.mp3")
        job = self.add("3-aaaaaa", [json.loads(body)["upload"]])
        self.assertIn("Could not get the Drums stem", job["custom_stems_error"], job["log"])
        self.assertEqual(sorted(p.name for p in out.iterdir()), before)

    def test_refused_requests(self):
        self.done_job("4-aaaaaa", LEAD)
        for name in ("notes.txt", "list.m3u8", ".mp3"):
            self.assertEqual(self.call("/api/job/stem-upload", b"x", id="4-aaaaaa", name=name)[0], 400, name)
        self.assertEqual(self.call("/api/job/stem-upload", b"x" * 200_000, id="9-aaaaaa", name="a.mp3")[0], 404)
        status, body = self.call("/api/job/stem-upload", b"x", id="4-aaaaaa", name="../../../drums.mp3")
        self.assertEqual((status, json.loads(body)["name"]), (201, "drums.mp3"))
        for lines in ("https://example.com/a.mp3", "upload:000000000000"):
            status = self.call("/api/job/custom-stems", b"", id="4-aaaaaa", stems=lines)[0]
            self.assertIn(status, (400, 409), lines)
        status, page = self.call("/custom", id="4-aaaaaa")
        self.assertEqual(status, 200)
        self.assertIn(b'type="file"', page)
        self.assertIn(b"/custom?id=4-aaaaaa", self.call("/job", id="4-aaaaaa")[1])


if __name__ == "__main__":
    unittest.main()
