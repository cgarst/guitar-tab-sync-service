"""app/stems.py against the separator's crate: python3 tests/test_stems.py"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
import stems  # noqa: E402


class Stems(unittest.TestCase):
    def test_the_version_is_the_crates(self):
        crate = (ROOT / "separator" / "Cargo.toml").read_text()
        self.assertEqual(stems.STEMS_VERSION, re.search(r'^version = "([^"]+)"', crate, re.M).group(1),
                         "change app/stems.py with the separator, so finished jobs are made again")

    def test_the_stem_format_follows_the_source(self):
        self.assertEqual([stems.mix_format_for(f"a.{e}") for e in ("mp3", "m4a", "wav", "FLAC")], ["mp3", "mp3", "flac", "flac"])


if __name__ == "__main__":
    unittest.main()
