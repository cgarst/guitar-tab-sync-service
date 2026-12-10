#!/usr/bin/env python3
"""A video's audio, with yt-dlp: the search behind GET /api/audio and the download of an audio job. It needs the downloader
venv's Python (yt-dlp), so the server runs the search as `youtube_audio.py <search text>`, which prints the matches as
JSON; on Android, where there is no second Python, the server imports it.

Only a video ID or the search text reaches yt-dlp, never an address the caller sent.
"""
import json
import os
import re
import sys

SEARCH_SIZE = 8
LIVE = ("is_live", "is_upcoming", "post_live")
AVOID = (
    "cover", "lesson", "tutorial", "reaction", "live", "acoustic", "remix", "mashup",
    "nightcore", "slowed", "reverb", "karaoke", "instrumental", "tribute", "parody",
    "backing", "no guitar", "no guitars",
)
titles = {}   # video ID -> title, as the last download saw it


def _fold(text):
    return " ".join(re.sub(r"[^\w]+", " ", (text or "").lower().replace("&", " and ")).split())


def best_match(matches, query=""):
    """Pick the best studio audio match from `search` results for `first=1`, preferring Topic / Official Audio and
    avoiding covers, live versions, lessons, and backing tracks unless those words appear in `query`."""
    if not matches:
        return None
    q_folded = _fold(query)
    q_words = set(q_folded.split())

    def score(m):
        title = m.get("title") or ""
        channel = m.get("channel") or ""
        t_folded = _fold(title)
        c_folded = _fold(channel)
        avoid_hit = any(
            (re.search(rf"\b{re.escape(w)}\b", t_folded) and not re.search(rf"\b{re.escape(w)}\b", q_folded))
            for w in AVOID
        )
        s = 0 if avoid_hit else 100
        if channel.lower().rstrip().endswith("- topic"):
            s += 4
        if re.search(r"\bofficial\s*(?:music\s*)?audio\b", title, re.I):
            s += 3
        elif re.search(r"\bofficial\b", title, re.I):
            s += 1
        if q_words:
            hay = set(t_folded.split()) | set(c_folded.split())
            s += len(q_words & hay)
        return s

    return max(matches, key=score)


def options(**extra):
    found = {"noplaylist": True, **extra}
    proxy = os.environ.get("YOUTUBE_PROXY_URL", "").strip()
    if proxy:
        found["proxy"] = proxy
    return found


def js_runtimes():
    """The JavaScript runtime the downloader gives yt-dlp (utils.get_js_runtimes), or none."""
    try:
        from utils import get_js_runtimes
        return get_js_runtimes()
    except ImportError:
        return None


def length_text(seconds):
    if not seconds:
        return ""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def search(query, size=SEARCH_SIZE):
    """[{title, channel, length, detail, url}] in YouTube's own order, without live streams."""
    import yt_dlp
    with yt_dlp.YoutubeDL(options(quiet=True, no_warnings=True, extract_flat="in_playlist")) as ydl:
        info = ydl.extract_info(f"ytsearch{size}:{query}", download=False)
    found = []
    for entry in (info or {}).get("entries") or []:
        video_id = str(entry.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or entry.get("live_status") in LIVE:
            continue
        channel = entry.get("channel") or entry.get("uploader") or ""
        length = length_text(entry.get("duration"))
        found.append({"title": entry.get("title") or video_id, "channel": channel, "length": length,
                      "detail": " · ".join(p for p in (channel, length) if p),
                      "url": f"https://www.youtube.com/watch?v={video_id}"})
    return found


def download_youtube_audio(video_id, output_path, trim_start=0.0):
    """The video's m4a audio as `output_path`, untouched. The signature is the downloader's, so that its retry serves
    both; `trim_start` is unused. A live stream ends the process: trying again would not help."""
    import yt_dlp
    # The "-drc" formats are the same audio with its loudness compressed.
    extra = {"format": "bestaudio[ext=m4a][format_id!$=-drc]/bestaudio[ext=m4a]", "outtmpl": str(output_path).replace("%", "%%"),
             "overwrites": True}
    runtimes = js_runtimes()
    if runtimes:
        extra["js_runtimes"] = runtimes
    with yt_dlp.YoutubeDL(options(**extra)) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        if info.get("is_live") or info.get("live_status") in LIVE:
            sys.exit("ERROR: Live streams are not supported.")
        titles[video_id] = info.get("title") or ""
        print(f"  Song: {titles[video_id] or video_id}", flush=True)
        ydl.process_ie_result(info, download=True)


def file_name(video_id):
    """What the finished file is called: the video's title, made safe for a file name."""
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", titles.get(video_id) or "")
    return f"{' '.join(title.split())[:100].strip(' .') or video_id}.m4a"


if __name__ == "__main__":
    sys.path.append(os.environ.get("UPSTREAM_DIR", "/opt/upstream"))
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(search(sys.argv[1]), ensure_ascii=False))
