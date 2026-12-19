#!/usr/bin/env python3
"""Offline tests for search-by-text: python3 tests/test_search.py
A local server stands in for the source's search API, and commands run through tests/cgi_adapter.py (v_* vars)."""
import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
from server import Server  # noqa: E402  (it listens without looking up the host's name, which is slow on some Macs)
import sources  # noqa: E402

HITS = [{"songId": 320, "artist": "Johann Sebastian Bach", "title": "Bourre In E Minor", "tracks": []},
        {"songId": 321, "artist": "Johann Sebastian Bach", "title": "Bourre In E Minor (live)"}]
SEEN = []


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        SEEN.append((u.path, q))
        if q["pattern"] in (["limited"], ["challenged"]):
            self.send_response(403 if q["pattern"] == ["limited"] else 429)
            if q["pattern"] == ["challenged"]:
                self.send_header("x-gate", "challenge")
            self.end_headers()
            return
        body = json.dumps([] if q["pattern"] == ["nothing"] else HITS[: int(q["size"][0])]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Search(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.data = tempfile.mkdtemp()  # a fresh job store per test, so no job is reused from another test

    def cgi(self, command, **params):
        env = {**os.environ, "DATA_DIR": self.data, "UPSTREAM_DIR": str(ROOT / "tests" / "fake_upstream"), "UPSTREAM_PYTHON": sys.executable, "SOURCE_URL": f"http://127.0.0.1:{self.srv.server_port}",
               **{f"v_{k}": v for k, v in params.items()}}
        p = subprocess.run([sys.executable, str(ROOT / "tests" / "cgi_adapter.py"), command], capture_output=True, env=env, timeout=30)
        head, _, body = p.stdout.partition(b"\n\n")
        status = int(head.split(b"\n")[0].split()[1])
        return status, body.decode()

    def test_search_lists_hits(self):
        status, body = self.cgi("api-search", q="johann sebastian bach bourre in e minor")
        self.assertEqual(status, 200)
        hits = json.loads(body)
        self.assertEqual([h["song"] for h in hits], ["320", "321"])
        self.assertEqual(hits[0]["artist"], "Johann Sebastian Bach")
        self.assertEqual(SEEN[-1][1]["pattern"], ["johann sebastian bach bourre in e minor"])

    def test_search_needs_text(self):
        self.assertEqual(self.cgi("api-search")[0], 400)

    def test_text_alone_starts_nothing_and_lists_the_matches(self):
        status, body = self.cgi("api-create", song="johann sebastian bach bourre in e minor")
        self.assertEqual(status, 409, body)
        doc = json.loads(body)
        self.assertEqual([m["song"] for m in doc["matches"]], ["320", "321"])
        self.assertEqual((doc["matches"][0]["artist"], doc["matches"][0]["title"]), ("Johann Sebastian Bach", "Bourre In E Minor"))
        self.assertEqual(doc["query"], "johann sebastian bach bourre in e minor")
        self.assertEqual(self.cgi("api-list")[1].strip(), "[]", "no job was created")

    def test_first_takes_the_first_result_and_says_what_it_was(self):
        status, body = self.cgi("api-create", song="johann sebastian bach bourre in e minor", first="1")
        self.assertEqual(status, 202, body)
        job = json.loads(body)
        self.assertEqual(job["song"], "320")
        self.assertEqual(job["matched"], {"query": "johann sebastian bach bourre in e minor", "artist": "Johann Sebastian Bach", "title": "Bourre In E Minor"})

    def test_q_works_as_an_alias(self):
        status, body = self.cgi("api-create", q="johann sebastian bach bourre in e minor", first="1", format="gp")
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["song"], "320")

    def test_confirming_with_the_id_starts_the_job(self):
        status, body = self.cgi("api-create", song="321")
        self.assertEqual((status, json.loads(body)["song"]), (202, "321"))
        self.assertNotIn("matched", json.loads(body))

    def test_id_and_url_do_not_search(self):
        n = len(SEEN)
        status, body = self.cgi("api-create", song="https://tabs.example.test/a/wsa/x-tab-s555")
        self.assertEqual((status, json.loads(body)["song"]), (202, "555"))
        self.assertEqual(len(SEEN), n)

    def test_no_match_is_a_400(self):
        status, body = self.cgi("api-create", song="nothing")
        self.assertEqual(status, 400)
        self.assertIn("No song matches", json.loads(body)["error"])

    def test_a_refused_search_names_the_server_and_is_not_a_502(self):
        why = "Search failed: 127.0.0.1 is rate limiting us (HTTP 403)"
        status, body = self.cgi("api-search", q="limited")
        self.assertEqual((status, json.loads(body)["error"]), (503, why))
        status, body = self.cgi("start", song="limited")
        self.assertEqual(status, 503)
        self.assertIn(why, body)
        status, body = self.cgi("api-create", song="limited")
        self.assertEqual((status, json.loads(body)["error"]), (400, why))

    def test_a_browser_check_is_explained(self):
        status, body = self.cgi("api-search", q="challenged")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"], "Search failed: 127.0.0.1 is asking for a browser check, "
                         "which this app cannot complete (HTTP 429). Try again later.")

    def test_the_downloaders_refusal_names_the_server(self):
        line = "requests.exceptions.HTTPError: 403 Client Error: Forbidden for url: https://tabs.example.test/api/meta/444"
        self.assertEqual(sources.rate_limit(line), "tabs.example.test is rate limiting us (HTTP 403)")
        line = ("requests.exceptions.HTTPError: 429 Client Error: The site asked for a human check before returning data "
                "from https://tabs.example.test/api/meta/444. Open the song and try again.")
        self.assertEqual(sources.rate_limit(line), "tabs.example.test is asking for a browser check, which this app cannot "
                         "complete (HTTP 429). Try again later.")
        self.assertIsNone(sources.rate_limit("404 Client Error: Not Found for url: https://tabs.example.test/api/meta/1"))

    def test_form_shows_results_for_text_and_starts_for_an_id(self):
        status, body = self.cgi("start", song="johann sebastian bach bourre in e minor")
        self.assertEqual(status, 200)
        self.assertIn("Bourre In E Minor (live)", body)
        self.assertIn('name="song" value="321"', body)
        status, _ = self.cgi("start", song="320")
        self.assertEqual(status, 303)


if __name__ == "__main__":
    unittest.main()
