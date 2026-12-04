"""YOUTUBE_PROXY_URL: the job's environment sends YouTube through the proxy and keeps the tab source and the model download direct."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
os.environ["SOURCE_URL"] = "https://tabs.example.test"
import gpsync  # noqa: E402
import stems  # noqa: E402


class ProxyEnv(unittest.TestCase):
    def test_unset_gives_nothing(self):
        self.assertEqual(gpsync.proxy_env({}), {})

    def test_proxy_with_direct_hosts(self):
        e = gpsync.proxy_env({"YOUTUBE_PROXY_URL": "http://u:p@home:18888"})
        self.assertEqual(e["HTTPS_PROXY"], "http://u:p@home:18888")
        self.assertEqual(e["https_proxy"], "http://u:p@home:18888")
        for h in ("localhost", "tabs.example.test"):
            self.assertIn(h, e["NO_PROXY"].split(","))

    def test_the_separator_does_not_get_the_youtube_proxy(self):
        environ = {"YOUTUBE_PROXY_URL": "http://u:p@home:18888", "PATH": "x"}
        environ.update(gpsync.proxy_env(environ))
        env = stems.environment(environ)
        self.assertFalse([k for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy") if k in env])
        self.assertEqual(env["PATH"], "x")

    def test_the_separator_keeps_another_proxy(self):
        self.assertEqual(stems.environment({"HTTPS_PROXY": "http://office:3128"})["HTTPS_PROXY"], "http://office:3128")


if __name__ == "__main__":
    unittest.main()
