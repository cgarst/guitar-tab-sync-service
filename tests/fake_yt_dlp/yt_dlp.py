"""Stand-in for the yt-dlp package, on PYTHONPATH in tests/test_audio.py: no network. It writes a real second of AAC."""
import subprocess


class YoutubeDL:
    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        if url.startswith("ytsearch"):
            if url.endswith(":nothing"):
                return {"entries": []}
            return {"entries": [{"id": "AAAAAAAAAAA", "title": "One", "channel": "A Band", "duration": 447.0},
                                {"id": "LLLLLLLLLLL", "title": "Live now", "live_status": "is_live"},
                                {"id": "BBBBBBBBBBB", "title": "One (cover)", "uploader": "Someone"}]}
        video = url.rsplit("=", 1)[1]
        return {"id": video, "title": 'A Band: "One"', "is_live": video == "LLLLLLLLLLL"}

    def process_ie_result(self, info, download=True):
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "aac",
                        self.options["outtmpl"].replace("%%", "%")], check=True)
