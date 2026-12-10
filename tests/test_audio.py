#!/usr/bin/env python3
"""Offline tests for GET /api/audio: python3 tests/test_audio.py (needs ffmpeg)
Commands run through tests/cgi_adapter.py; tests/fake_yt_dlp stands in for yt-dlp."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = json.loads((ROOT / "app" / "openapi.json").read_text(encoding="utf-8"))
LINK = "https://youtu.be/AAAAAAAAAAA"


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Audio(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp()

    def cgi(self, command, max_level="", **params):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HTTP_", "v_", "AUTH_"))}
        env.update(DATA_DIR=self.data, UPSTREAM_DIR=str(ROOT / "tests" / "fake_upstream"), UPSTREAM_PYTHON=sys.executable,
                   SOURCE_URL="http://127.0.0.1:9", PUBLIC_BASE_URL="http://h", PYTHONPATH=str(ROOT / "tests" / "fake_yt_dlp"),
                   GPSYNC_RETRY_PAUSE="0", MAX_LEVEL=max_level, **{f"v_{k}": v for k, v in params.items()})
        p = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), command], capture_output=True, env=env, timeout=60)
        head, _, body = p.stdout.partition(b"\n\n")
        self.assertTrue(head, p.stderr.decode(errors="replace"))
        return int(head.split()[1]), body

    def json(self, command, **params):
        status, body = self.cgi(command, **params)
        return status, json.loads(body)

    def finished(self, job_id):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            _, job = self.json("api-job", id=job_id)
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.1)
        self.fail("the job did not finish")

    def test_search_text_lists_matches_and_starts_nothing(self):
        status, doc = self.json("api-audio", q="a band one")
        self.assertEqual(status, 409, doc)
        self.assertEqual([m["url"][-11:] for m in doc["matches"]], ["AAAAAAAAAAA", "BBBBBBBBBBB"], "no live stream")
        self.assertEqual(doc["matches"][0]["detail"], "A Band · 7:27")
        ext = SPEC["paths"]["/api/audio"]["get"]["responses"]["409"]["x-choices"]
        for key in ("label", "value", "detail"):
            self.assertIn(ext[key][1:], doc[ext["items"][1:]][0])
        self.assertEqual(ext["parameter"], "q")
        self.assertEqual(self.json("api-list")[1], [])
        self.assertEqual(self.cgi("api-audio", q="nothing")[0], 400)
        self.assertEqual(self.cgi("api-audio")[0], 400)

    def test_a_link_makes_one_m4a(self):
        status, job = self.json("api-audio", q=LINK)
        self.assertEqual((status, job["id"], job["output"]), (202, "vAAAAAAAAAAA", "best"))
        job = self.finished(job["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual((job["file"], job["name"], job["steps"]), ("A Band One.m4a", 'A Band: "One"', 2))
        self.assertNotIn("outputs", job)
        status, body = self.cgi("api-file", id=job["id"], output="best")
        self.assertEqual((status, body[4:8]), (200, b"ftyp"))
        self.assertLess(body.index(b"moov"), body.index(b"mdat"), "the index is at the front")
        status, again = self.json("api-audio", q="https://www.youtube.com/watch?v=AAAAAAAAAAA&list=x")
        self.assertEqual((status, again["id"], again["status"]), (200, job["id"], "done"))
        self.assertEqual(self.cgi("api-make", id=job["id"], output="stems")[0], 409)
        for command in ("job", "index"):
            status, page = self.cgi(command, id=job["id"])
            self.assertEqual(status, 200)
            self.assertIn(b"A Band: &quot;One&quot;", page)

    def test_a_live_stream_fails_with_the_reason(self):
        _, job = self.json("api-audio", q="https://youtu.be/LLLLLLLLLLL")
        job = self.finished(job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("Live streams", job["error"])

    def test_only_a_video_link_is_fetched(self):
        for q in ("https://example.com/a.mp3", "https://www.youtube.com/playlist?list=PL1"):
            self.assertEqual(self.cgi("api-audio", q=q)[0], 400, q)
        self.assertEqual(self.json("api-list")[1], [])

    def test_a_service_without_audio_downloads_neither_offers_nor_lists_it(self):
        self.assertEqual(self.cgi("api-audio", q=LINK, max_level="1")[0], 404)
        self.assertNotIn(b"/api/audio", self.cgi("opensearch", max_level="1")[1])
        self.assertIn(b'type="audio/mp4" method="get" template="http://h/api/audio?q={searchTerms}"', self.cgi("opensearch")[1])
        self.assertIn(b'value="http://h/api/audio?q=%s"', self.cgi("index")[1])   # the Integrations dialog
        self.assertNotIn(b"/api/audio", self.cgi("index", max_level="1")[1])

    def test_first_starts_the_best_match_for_search_text(self):
        status, job = self.json("api-audio", q="a band one", first="1")
        self.assertEqual((status, job["id"], job["output"]), (202, "vAAAAAAAAAAA", "best"))
        job = self.finished(job["id"])
        self.assertEqual(job["status"], "done", job.get("error"))

        sys.path.insert(0, str(ROOT / "app"))
        import youtube_audio
        picked = youtube_audio.best_match([
            {"title": "Pull Me Under (Guitar Cover)", "channel": "GuitarGuy", "url": "https://www.youtube.com/watch?v=CCCCCCCCCCC"},
            {"title": "Dream Theater - Pull Me Under (Official Video)", "channel": "Rhino", "url": "https://www.youtube.com/watch?v=DDDDDDDDDDD"},
            {"title": "Pull Me Under", "channel": "Dream Theater - Topic", "url": "https://www.youtube.com/watch?v=EEEEEEEEEEE"},
        ], "Dream Theater Pull Me Under")
        self.assertEqual(picked["url"][-11:], "EEEEEEEEEEE")

        live_song = youtube_audio.best_match([
            {"title": "Oasis - Live Forever (Cover)", "channel": "SomeGuy", "url": "https://www.youtube.com/watch?v=CCCCCCCCCCC"},
            {"title": "Oasis - Live Forever (Official Audio)", "channel": "Oasis", "url": "https://www.youtube.com/watch?v=EEEEEEEEEEE"},
        ], "Oasis Live Forever")
        self.assertEqual(live_song["url"][-11:], "EEEEEEEEEEE")


if __name__ == "__main__":
    unittest.main()
