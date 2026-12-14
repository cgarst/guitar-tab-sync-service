#!/usr/bin/env python3
"""Runs one MPAK job: `mpak_job.py --song <id>` in the job's output directory. Started by gpsync.py with the
the downloader venv's Python (it needs yt-dlp and requests).

Unlike sync.py, which writes a single *_synced.gp with the audio embedded, this keeps the pieces apart:
the plain tab, the untrimmed YouTube audio and the source's own bar times. It runs the downloader's `sync.py --raw`
(needs a release that has the flag) and imports its other functions rather than re-implementing them.

It makes every output that applies: the Guitar Pro file, a pack of the full band, a pack of the full band and the source's
backing video (two recordings, each with its own sync), and a pack with the six stems. A missing stem separator or backing
video skips that pack.
Every job also makes a lite pack (Level 1 to people): the tab, and each of the source's videos as a YouTube recording with
its own sync, with no audio files. With `--lite` that is all a job makes, in two steps (1 tab and sync points, 2 pack): nothing is downloaded from
YouTube, and neither ffmpeg nor the stem separator is used.
With `--resume` (the "Make" button for Level 5) it runs steps 3 and 4 from the files a job without stems left in work/.
With `--custom-stems <request.json>` it makes a pack with stems the person supplied, aligned to the audio of a finished
job's full band pack (steps: 1 that pack's audio, 2 the stems, 3 alignment, 4 pack). It needs NumPy.
Steps (printed as [n/4]; parsed by gpsync.py):
    1 tab and audio (song metadata, video points, tab, audio)   2 backing audio   3 stems   4 pack
The runner's shared sync lock is released after step 2 (this creates the file named by GPSYNC_LOCK_RELEASE): the minutes
the separation takes must not block other jobs' downloads. Separations have a lock of their own (separate.lock in
DATA_DIR), since each wants all the memory and processor it can get; while a job waits for it, the file named by
GPSYNC_WAITING exists, and the wait does not count toward the job's time limit.
"""
import argparse
import contextlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, urlparse

APP = Path(__file__).resolve().parent
UPSTREAM = Path(os.environ.get("UPSTREAM_DIR", "/opt/upstream"))
sys.path.insert(0, str(APP))
sys.path.append(str(UPSTREAM))

import custom_stems  # noqa: E402
import levels  # noqa: E402
import mpak  # noqa: E402
import on_android  # noqa: E402
import platform_compat  # noqa: E402
import sources  # noqa: E402
import stems as separator  # noqa: E402
from levels import MAX_LEVEL  # noqa: E402

STEPS = 4
LITE_STEPS = 2
AUDIO_STEPS = 2


def step(n, text, steps=STEPS):
    print(f"\n[{n}/{steps}] {text}", flush=True)


def release_lock():
    marker = os.environ.get("GPSYNC_LOCK_RELEASE")
    if marker:
        Path(marker).touch()


def score_origin():
    """The score's `origin` (SPEC section 6.4): the source's host name, a name for people. None when the source is unknown."""
    try:
        return urlparse(sources.source().base_url).hostname
    except sources.SourceError:
        return None


DOWNLOAD_ATTEMPTS = 3
RETRY_PAUSE = float(os.environ.get("GPSYNC_RETRY_PAUSE", "8"))  # seconds, times the attempt number


def download_audio(sync, video_id, path):
    """The downloader's download, tried up to DOWNLOAD_ATTEMPTS times: YouTube now and then answers a media request with HTTP 403 and
    the same request works a moment later. Raises the last error."""
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            sync.download_youtube_audio(video_id, path, trim_start=0.0)
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError("no file was produced")
            return
        except Exception as e:
            path.unlink(missing_ok=True)
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            print(f"  Download failed ({e}); trying again ({attempt + 1}/{DOWNLOAD_ATTEMPTS})...", flush=True)
            time.sleep(RETRY_PAUSE * attempt)


def run_script(cmd, cwd, on_line):
    """Run `cmd` ([python, script, argument, ...]) in `cwd`, passing on_line each line it prints. Returns its exit code. On
    Android the script runs in this process, and on_line is also told where to print."""
    if on_android.ENABLED:
        return on_android.run_script(cmd[1:], cwd, on_line)
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in p.stdout:
        on_line(line)
    return p.wait()


def run_upstream_raw(song_id, work):
    """Run `sync.py --song <id> --raw` in `work`, retried like download_audio, with its output shown live. It names its files
    after the song, so they are found by the sync JSON it writes. Returns (tab, raw audio, synced gp) as Paths and the parsed sync
    JSON (artist, title, revision, bar times). It carries on without audio when a download fails, so the file is checked."""
    cmd = [sys.executable, str(UPSTREAM / "sync.py"), "--song", str(song_id), "--raw"]
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        for f in (*work.glob("*.gp"), *work.glob("*_raw.mp3"), *work.glob("*_sync.json"), *work.glob(".tmp_audio.mp3")):
            f.unlink()
        seen = []

        def show(line, out=None):
            seen.append(line)
            # The downloader's own "[n/5]" headings would be read as this job's progress, so they are shown with parentheses.
            print("  | " + re.sub(r"\[(\d)/(\d)\]", r"(\1/\2)", line.rstrip("\n")), file=out, flush=True)

        returncode = run_script(cmd, work, show)
        # The downloader carries on without audio when YouTube refuses, so the reason is in its output, not in its exit code.
        why = next((m.group(1) for l in reversed(seen) if (m := re.search(r"Audio download failed: (?:ERROR: )?(.*)", l))), None)
        found = sorted(work.glob("*_sync.json"))
        if returncode == 0 and len(found) == 1:
            data = json.loads(found[0].read_text())
            raw_base = found[0].name[:-len("_sync.json")]
            vid_suffix = f"_{quote(data['videoId'], safe='')}"
            # v1.2.2+ pairs raw audio and sync JSON by video ID; older releases use the plain tab stem.
            base = raw_base[:-len(vid_suffix)] if raw_base.endswith(vid_suffix) else raw_base
            tab, synced = work / f"{base}.gp", work / f"{base}_synced.gp"
            raw = work / f"{raw_base}_raw.mp3"
            if tab.is_file() and raw.is_file() and raw.stat().st_size > 0:
                return tab, raw, synced, data
        if attempt == DOWNLOAD_ATTEMPTS:
            limited = next((r for l in reversed(seen) if (r := sources.rate_limit(l))), None)
            if returncode != 0 and limited:
                raise RuntimeError(limited)
            if why and "not a bot" in why and not os.environ.get("YOUTUBE_PROXY_URL"):
                why += " (YouTube blocks datacenter addresses; set YOUTUBE_PROXY_URL to use a home proxy)"
            raise RuntimeError(f"Audio download failed: {why}" if why else "Audio download failed: no audio was produced"
                               if returncode == 0 else f"The tab and audio downloader exited with {returncode}")
        print(f"  The tab and audio downloader failed; trying again ({attempt + 1}/{DOWNLOAD_ATTEMPTS})...", flush=True)
        time.sleep(RETRY_PAUSE * attempt)


def choose_backing(candidates, meta):
    """The backing video the source's player opens: a backing entry is the mix without its `tracks`, and the player opens the one
    that leaves out the song's default track (`defaultTrack`). Falls back to the one for the popular guitar track, then to the
    first. `candidates` are entries with `tracks` and `points`, in the source's order; only those with bar times count."""
    candidates = [c for c in candidates if c.get("points")]
    for key in ("defaultTrack", "popularTrackGuitar"):
        track = meta.get(key)
        if track is None:
            continue
        for c in candidates:
            if isinstance(c.get("tracks"), list) and track in c["tracks"]:
                return c
    return candidates[0] if candidates else None


def backing_label(entry):
    """"Backing (without Guitar)": a backing video is the mix without the instruments the source lists as `without`. Plain "Backing"
    when it lists none (an older release does not)."""
    names = [n.title() for n in entry.get("without") or []]
    return f"Backing (without {', '.join(names)})" if names else "Backing"


VIDEO_ORDER = ("backing", "solo", "alternative")   # then any other feature, in the source's order


def video_label(feature, item):
    if feature == "backing":
        return backing_label(item)
    names = ", ".join(n.title() for n in item.get("only") or [])
    name = re.sub(r"[_-]+", " ", feature).capitalize()
    return f"{name} ({names})" if names else name


def lite_videos(categories, meta, mix_video_id, revision_id, bars=None):
    """Every video besides the mix's as a recording of a lite pack (mpak.build_manifest's `videos`). `categories` maps a feature
    (backing, solo, ...) to its entries with `videoId` and `points`. The backing video the full packs use comes first."""
    first = choose_backing(categories.get("backing", []), meta)
    videos, ids, labels = [], {"mix"}, {}
    for feature in sorted(categories, key=lambda f: VIDEO_ORDER.index(f) if f in VIDEO_ORDER else len(VIDEO_ORDER)):
        items = sorted(categories[feature], key=lambda i: i is not first)
        for item in items:
            if not item.get("points") or item["videoId"] == mix_video_id:
                continue
            slug = re.sub(r"[^A-Za-z0-9_-]", "-", feature)[:48]
            rec_id, n = slug, 1
            while rec_id in ids:
                n += 1
                rec_id = f"{slug}-{n}"
            ids.add(rec_id)
            label = video_label(feature, item)
            labels[label] = labels.get(label, 0) + 1
            if labels[label] > 1:
                label = f"{label} {labels[label]}"
            videos.append({"id": rec_id, "role": "alternate" if feature == "alternative" else feature, "label": label,
                           "video_id": item["videoId"],
                           "sync": mpak.json_bytes(mpak.build_sync(item["points"], item["videoId"], revision_id, rec_id, bars))})
    return videos


def build_lite_pack(out, *, title, artist, gp_path, video_id, points, revision_id, categories, meta):
    bars = mpak.played_bars(gp_path)
    sync_bytes = mpak.json_bytes(mpak.build_sync(points, video_id, revision_id, bars=bars))
    videos = lite_videos(categories, meta, video_id, revision_id, bars)
    manifest = mpak.build_manifest(title=title, artist=artist, score_path=gp_path, mix_path=None, stems=[], video_id=video_id,
                                   sync_bytes=sync_bytes, origin=score_origin(), videos=videos)
    mpak.write_mpak(out, manifest, sync_bytes, gp_path, None, [], videos=videos)
    print(f"  Level 1 pack: {1 + len(videos)} YouTube recording(s)", flush=True)


def lite_job(song_id):
    """`--lite`: the lite pack alone, from the downloader's own functions (its sync.py always downloads the audio)."""
    import gen_gp
    import sync

    step(1, "Fetching the tab and sync points...", LITE_STEPS)
    work = Path("work-lite")   # not work/: this also runs in a finished job, which may keep audio there for the stems
    work.mkdir(exist_ok=True)
    try:
        meta = sync.fetch_song_meta(song_id)
        artist, title, revision_id = meta["artist"], meta["title"], meta["revisionId"]
        print(f"  Song: {artist} - {title}\n  Latest revision: {revision_id}", flush=True)
        entries = sync.fetch_video_points(song_id, revision_id)
        mix = sync.select_video_entry(entries) if entries else None
        if not (mix and mix.get("points")):
            sys.exit("ERROR: The source has no sync points for this song.")
        categories = {}
        for e in entries:
            feature = e.get("feature")
            if feature is None or e.get("status") != "done" or not e.get("points"):
                continue
            items = categories.setdefault(feature, [])
            if any(i["videoId"] == e["videoId"] for i in items):
                continue
            item = dict(e)
            key = {"backing": "without", "solo": "only"}.get(feature)
            if key and key not in item and hasattr(sync, "entry_instruments"):
                item[key] = sync.entry_instruments(meta, e)
            items.append(item)
        # The same file name as the downloader gives the tab.
        base = "".join(c for c in f"{artist} - {title}" if c.isalnum() or c in " -_").strip() or "output"
        gp_path = work / f"{base}.gp"
        gp_meta, tracks = gen_gp.fetch_all_tracks(song_id)
        gen_gp.generate_gp(tracks, gp_path, gp_meta)
    except Exception as e:
        sys.exit(f"ERROR: Could not fetch the tab: {sources.rate_limit(e) or e}")
    check_points(gp_path, mix["points"])
    step(2, "Packing the Level 1 .mpak...", LITE_STEPS)
    out = Path(f"{base} (lite).mpak")
    build_lite_pack(out, title=title, artist=artist, gp_path=gp_path, video_id=mix["videoId"], points=mix["points"],
                    revision_id=revision_id, categories=categories, meta=meta)
    shutil.rmtree(work, ignore_errors=True)
    print(f"Saved: {out}")
    print("\nDone!")


def check_points(gp_path, points):
    """The number of bars the tab plays, or None. Says so when the source lists more bar times than that; the packs leave
    the extra ones off."""
    bars = mpak.played_bars(gp_path)
    if bars and len(points) > bars:
        print(f"  The source lists {len(points)} bar times and the tab plays {bars} bars; the last {len(points) - bars} are left out.")
    return bars


@contextlib.contextmanager
def separation_turn():
    """Hold the lock that lets one separation run at a time, waiting for it if need be. Yields the seconds waited."""
    path = Path(os.environ.get("DATA_DIR") or tempfile.gettempdir()) / "separate.lock"
    marker = os.environ.get("GPSYNC_WAITING")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as lock:
        started = time.monotonic()
        if not platform_compat.try_lock(lock):
            print("  Waiting for another separation", flush=True)
            if marker:
                Path(marker).touch()
            while not platform_compat.try_lock(lock):
                time.sleep(0.5)
            if marker:
                Path(marker).unlink(missing_ok=True)
        try:
            yield time.monotonic() - started
        finally:
            platform_compat.unlock(lock)


def separate(mix_path, work, deadline):
    """All six stems of the mix, made in `work`: [(name, Path)]. Time spent waiting for a turn is added to the deadline."""
    with separation_turn() as waited:
        return separator.separate(mix_path, work, deadline + waited if deadline else None)


def check_separator():
    """Raises StemsError saying why stems cannot be made, or says what will make them."""
    info = separator.check()
    print(f"Stem separator {info['version']} is ready ({', '.join(info['devices'])})", flush=True)


def build_pack(out, *, title, artist, gp_path, mix_path, stems, video_id, sync_bytes, backing=None):
    if stems:   # all six add up to the mix, so its audio file would be the same sound twice
        mix_path = None
    manifest = mpak.build_manifest(title=title, artist=artist, score_path=gp_path, mix_path=mix_path, stems=stems,
                                   video_id=video_id, sync_bytes=sync_bytes, origin=score_origin(), backing=backing)
    mpak.write_mpak(out, manifest, sync_bytes, gp_path, mix_path, stems, backing=backing)


RESUME = "resume.json"   # work/resume.json: what making the stems later needs when a job has no stems


def save_resume(work, **state):
    """Keep the downloaded audio and tab so the separation and packing can be run again without downloading anything."""
    (work / RESUME).write_text(json.dumps(state))


def resume_stems(deadline):
    """`--resume`: steps 3 and 4 again for a job whose separation failed, from the files kept in work/. Adds the stems pack to
    the outputs already made. A failure is a warning, as in a first run: the job keeps its other outputs and can be retried again."""
    work = Path("work")
    try:
        st = json.loads((work / RESUME).read_text())
        gp_path, mix_path = work / st["gp"], work / st["mix"]
        if not (gp_path.is_file() and mix_path.is_file()):
            raise OSError("missing file")
    except (OSError, ValueError, KeyError):
        sys.exit("ERROR: The downloaded audio is no longer there, so the stems cannot be made. Start the song again.")
    try:
        check_separator()
    except separator.StemsError as e:
        print(f"WARNING: stems skipped: {e}", flush=True)
        return
    step(3, "Separating stems...")
    try:
        stems = separate(mix_path, work, deadline)
    except Exception as e:
        print(f"WARNING: stems skipped: {e}", flush=True)
        return
    step(4, "Packing the stems .mpak...")
    sync_bytes = mpak.json_bytes(mpak.build_sync(st["points"], st["video_id"], st["revision_id"], bars=mpak.played_bars(gp_path)))
    out = Path(f"{st['base']} (AI stems).mpak")
    build_pack(out, title=st["title"], artist=st["artist"], gp_path=gp_path, mix_path=mix_path, stems=stems,
               video_id=st["video_id"], sync_bytes=sync_bytes)
    shutil.rmtree(work, ignore_errors=True)
    print(f"Saved: {out}")
    print("\nDone!")


def ffmpeg(*args):
    run = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *args], capture_output=True, text=True, errors="replace")
    if run.returncode:
        raise RuntimeError(f"ffmpeg failed: {run.stderr.strip()[-300:]}")


def input_args(src):
    """The ffmpeg arguments that open `src`. Only an ordinary audio or video container is opened (custom_stems.DEMUXERS)."""
    return ["-format_whitelist", custom_stems.DEMUXERS, "-protocol_whitelist", "file", "-i", str(src)]


def read_args(src):
    """The ffmpeg arguments that read `src`'s first audio stream."""
    return [*input_args(src), "-map", "0:a:0", "-map_metadata", "-1"]


def check_audio(src):
    """Raises RuntimeError unless `src` is audio that can be read."""
    ffmpeg(*read_args(src), "-t", "1", "-f", "null", "-")


def is_aac(src):
    try:
        ffmpeg(*read_args(src), "-t", "1", "-c:a", "copy", "-f", "adts", os.devnull)   # ADTS holds nothing but AAC
    except RuntimeError:
        return False
    return True


def write_audio(src, dst, delay=0.0, gain=0.0):
    """`src` as the AAC .m4a file `dst`, `delay` seconds later and `gain` dB louder: silence is added to its start, or
    taken off it when `delay` is negative. An AAC .m4a that needs no change is copied."""
    if abs(delay) < 0.001 and not gain and src.suffix.lower() == ".m4a" and is_aac(src):
        shutil.copyfile(src, dst)
        return
    filters = []
    if delay >= 0.001:
        filters = [f"adelay={round(delay * 1000)}:all=1"]
    elif delay <= -0.001:
        filters = [f"atrim=start={-delay:.4f},asetpts=PTS-STARTPTS"]
    if gain:
        filters.append(f"volume={gain:.1f}dB")
    ffmpeg(*read_args(src), *(["-af", ",".join(filters)] if filters else []), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst))


def read_wav(path):
    """(sample rate, channels, samples) of a 32-bit float WAV file as ffmpeg writes it."""
    with open(path, "rb") as f:
        f.seek(12)
        rate = channels = None
        while True:
            name, size = struct.unpack("<4sI", f.read(8))
            if name == b"data":
                break
            chunk = f.read(size + size % 2)
            if name == b"fmt ":
                channels, rate = struct.unpack_from("<HI", chunk, 2)
        start = f.tell()
    import numpy as np
    count = (os.path.getsize(path) - start) // (4 * channels) * channels
    return rate, channels, np.fromfile(path, "<f4", count, offset=start).reshape(-1, channels)


def write_wav(path, rate, samples):
    channels = samples.shape[1]
    with open(path, "wb") as f:
        f.write(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + samples.nbytes, b"WAVE", b"fmt ", 16, 3, channels, rate,
                            rate * channels * 4, channels * 4, 32, b"data", samples.nbytes))
        samples.tofile(f)


def spliced(samples, rate, stretches):
    """`samples` with each of its `stretches`, [(from this time in it, delay in seconds)], that much later, crossfading
    from one to the next. Silence fills what no sample moves to."""
    import numpy as np
    shifts = [round(delay * rate) for _, delay in stretches]
    length = max(len(samples) + shifts[-1], 0)
    # where each stretch starts in the result
    edges = [0] + [min(max(round(start * rate) + (shifts[i - 1] + shifts[i]) // 2, 0), length)
                   for i, (start, _) in enumerate(stretches) if i] + [length]
    half = round(0.01 * rate)
    out = np.zeros((length, samples.shape[1]), np.float32)
    for i, shift in enumerate(shifts):
        first = max(edges[i] - half, 0) if i else 0
        last = min(edges[i + 1] + half, length) if i + 1 < len(shifts) else length
        gain = np.ones(max(last - first, 0), np.float32)
        for edge, rising in ((edges[i], True), (edges[i + 1], False)):
            if (i if rising else i + 1 < len(shifts)):
                ramp = np.clip((np.arange(first, last) - (edge - half)) / (2 * half), 0, 1).astype(np.float32)
                gain *= ramp if rising else 1 - ramp
        low, high = max(first, shift), min(last, len(samples) + shift)
        if high > low:
            out[low:high] += samples[low - shift:high - shift] * gain[low - first:high - first, None]
    return out


def write_stem(src, dst, pad, stretches, gain=0.0):
    """`src` as the AAC .m4a file `dst`, `pad` seconds later, with its `stretches` moved (see spliced) and `gain` dB
    louder."""
    if len(stretches) == 1:
        return write_audio(src, dst, pad + stretches[0][1], gain)
    decoded, moved = dst.with_suffix(".decoded.wav"), dst.with_suffix(".moved.wav")
    ffmpeg(*read_args(src), "-c:a", "pcm_f32le", str(decoded))
    rate, _, samples = read_wav(decoded)
    write_wav(moved, rate, spliced(samples, rate, [(start, pad + delay) for start, delay in stretches]))
    del samples
    decoded.unlink()
    write_audio(moved, dst, gain=gain)
    moved.unlink()


def reference_from(pack, work):
    """What aligning needs from a full band pack: (manifest, score Path, mix audio Path, the mix's sync file as bytes)."""
    with zipfile.ZipFile(pack) as z:
        manifest = json.loads(z.read("manifest.json"))
        score = manifest["scores"][0]
        mix = next(r for r in manifest["recordings"] if r["id"] == "mix")
        audio = next(s for s in mix["sources"] if s["type"] == "file")
        paths = []
        for name in (score["path"], audio["path"]):
            path = work / Path(name).name
            with z.open(name) as src, open(path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            paths.append(path)
        sync = z.read("sync/mix.json")
    return manifest, paths[0], paths[1], sync


def mix_audio(sources, dst):
    """The sum of `sources`, which start together, as the float WAV file `dst`: nothing is turned down or clipped."""
    inputs = [arg for src in sources for arg in input_args(src)]
    graph = "".join(f"[{i}:a:0]" for i in range(len(sources))) + f"amix=inputs={len(sources)}:duration=longest:normalize=0"
    ffmpeg(*inputs, "-filter_complex", graph, "-map_metadata", "-1", "-c:a", "pcm_f32le", str(dst))


def custom_sources(request, manifest):
    """The stems to pack, each with its instrument and label told before anything is downloaded, and "parts": the stems of
    the request that make it up (several for a drum kit supplied in pieces)."""
    song = manifest.get("song", {})
    found, unknown = [], []
    for stem in request["stems"]:
        if "video" in stem:
            what, name = f"https://youtu.be/{stem['video']}", ""
            if not stem["given"]:
                try:
                    name = custom_stems.video_title(stem["video"])
                except (OSError, ValueError, KeyError) as e:
                    print(f"  Could not read the title of {what}: {e}", flush=True)
        else:
            what = stem["name"]
            name = Path(what).stem
        words = (song.get("title"), song.get("artist"))
        instrument, label = custom_stems.identify(stem["given"], name, words)
        if instrument is None:
            unknown.append(f"{what} ({name})" if "video" in stem and name else what)
        found.append({**stem, "what": what, "instrument": instrument, "label": label,
                      "piece": custom_stems.is_piece(stem["given"], name, words)})
    if unknown:
        sys.exit("ERROR: Could not tell the instrument of: " + "; ".join(unknown)
                 + ". Start its line with the instrument, for example \"guitar: <address>\", or rename the file.")
    groups = custom_stems.combined(found)
    stems = [{"instrument": g[0]["instrument"], "label": g[0]["label"] if len(g) == 1 else None, "parts": g} for g in groups]
    for stem, (stem_id, _, label) in zip(stems, custom_stems.named([(s["instrument"], s["label"]) for s in stems])):
        stem.update(id=stem_id, label=label)
        mixed = " (mixed into one)" if len(stem["parts"]) > 1 else ""
        print(f"  {label}: {', '.join(p['what'] for p in stem['parts'])}{mixed}", flush=True)
    return stems


def align_stems(mix_path, paths, labels, match_volumes=True):
    """Where the stems sit on the mix: (alignment of the stems together, [for each stem, the [(from this time in it,
    seconds)] that it must be delayed by to agree with the mix beyond that], the time at which the first of the stems so
    moved is heard, [the dB to change each by to balance them as the mix does]). They are aligned as their sum, since one
    instrument alone often cannot be. Without `match_volumes` no volume is changed."""
    try:
        import numpy as np
        import align
        import balance
    except ImportError as e:
        sys.exit(f"ERROR: Aligning stems needs NumPy, which is not installed ({e}).")
    reference = align.decode(mix_path)
    parts = [align.decode(p) for p in paths]
    length = max(map(len, parts))
    total = np.zeros(length, np.float32)
    for label, part in zip(labels, parts):
        total[:len(part)] += part
        short = (length - len(part)) / align.ANALYSIS_RATE
        if short > 1:
            print(f"  WARNING: {label} is {short:.1f} s shorter than the longest stem; the stems may not line up.", flush=True)
    try:
        found = align.find_alignment(reference, total)
    except align.AlignError as e:
        sys.exit(f"ERROR: The stems could not be aligned to the song: {e}")
    print(f"  The song starts {found.offset:+.3f} s from the start of the stems, speed difference {found.drift * 100:+.3f}% "
          f"({found.windows} of {found.total} windows agree)", flush=True)
    for first, last in found.unfit:
        print(f"  WARNING: the stems do not fit the song from {first:.0f} s to {last:.0f} s.", flush=True)
    delays = []
    for label, part in zip(labels, parts):
        stretches, clear = align.part_delays(reference, part, found)
        if stretches is None:
            why = f"too few of its {clear} clear measurements agree" if clear else "it is not heard clearly in the song"
            print(f"  {label}: could not be checked on its own ({why}); kept with the others", flush=True)
            delays.append([(0.0, 0.0)])
            continue
        lags = [lag for _, lag in stretches]
        if max(map(abs, lags)) <= 0.010:
            print(f"  {label}: in place", flush=True)
            delays.append([(0.0, 0.0)])
            continue
        if len(stretches) == 1:
            print(f"  {label}: {off_by(lags[0])}; moved into place", flush=True)
        else:
            print(f"  {label}: out of step by an amount that changes along the song, from {off_by(min(lags))} to "
                  f"{off_by(max(lags))}; moved into place in {len(stretches)} stretches", flush=True)
        delays.append(stretches)
    sound = min(align.first_sound(part) + stretches[0][1] for part, stretches in zip(parts, delays))
    if match_volumes:
        gains = match_levels(balance, reference, parts, found, labels)
    else:
        gains = [0.0] * len(parts)
        print("  Stem volumes: unchanged, as asked", flush=True)
    return found, delays, sound, gains


def match_levels(balance, reference, parts, found, labels):
    """The dB to change each stem by to balance them as the song's mix does, saying what was found."""
    levels = balance.levels(reference, parts, found.to_source)
    if levels is None:
        print("  Stem volumes: unchanged, as the stems do not add up to the song (is an instrument missing?)", flush=True)
        return [0.0] * len(parts)
    gains = balance.changes(levels)
    if not any(gains):
        why = "they already match it" if sum(level is not None for level in levels) > 1 else "too few could be measured"
        print(f"  Stem volumes: unchanged, as {why}", flush=True)
        return gains
    print("  Stem volumes, to match the song: " + ", ".join(f"{label} {gain:+.1f} dB" for label, gain in zip(labels, gains)),
          flush=True)
    for label, level, gain in zip(labels, levels, gains):
        if level is None:
            print(f"  WARNING: the volume of {label} in the song could not be told; it is changed by {gain:+.1f} dB, "
                  "as is typical of the others.", flush=True)
    return gains


def off_by(lag):
    """In words, a stem that has to be delayed by `lag` seconds."""
    return f"{abs(lag) * 1000:.0f} ms {'early' if lag > 0 else 'late'}"


SOUND_MARGIN = 0.05   # of the silence before the stems' first sound, which is never cut


def start_shift(song_start, first_point, sound):
    """Seconds to move all stems by: silence to add to their start, or (negative) to cut from it. `song_start` is where
    the song's audio starts on the stems' timeline, `first_point` the first bar there, `sound` their first sound."""
    if first_point < 0:   # no bar may fall before the stems begin
        return math.ceil(-first_point * 1000) / 1000   # up: rounding down would leave the bar before 0
    # what the stems have before the song's audio starts is cut, as far as it is silent and holds no bar
    cut = min(song_start, sound - SOUND_MARGIN, first_point)
    return -int(cut * 1000) / 1000 if cut >= 0.001 else 0.0


def custom_job(request_path):
    """`--custom-stems`: a pack with the supplied stems. The stems keep their own timeline, less any silence they have
    before the song's audio starts: the source's bar times are moved onto it. Otherwise only a stem that is out of step
    is changed, and their volumes, which are balanced as in the song."""
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    pack = Path(request["pack"])
    base = pack.name.removesuffix(" (full band).mpak")
    work = Path("work")
    work.mkdir(exist_ok=True)

    step(1, "Reading the song's audio...")
    try:
        manifest, score_path, mix_path, mix_sync = reference_from(pack, work)
        sync = json.loads(mix_sync)
        points = sync["points"]
        if not points or not all(isinstance(p, (int, float)) for p in points):
            raise ValueError("its sync is not a list of bar times")
        points = points[:check_points(score_path, points)]   # a full band pack made before this could list too many
    except (OSError, ValueError, KeyError, StopIteration, zipfile.BadZipFile) as e:
        sys.exit(f"ERROR: The full band pack could not be read: {e}")
    song = manifest.get("song", {})
    print(f"  Song: {song.get('artist')} - {song.get('title')}", flush=True)

    step(2, "Getting the stems...")
    stems = custom_sources(request, manifest)
    if any("video" in p for s in stems for p in s["parts"]):
        import sync as downloader
    for stem in stems:
        paths = []
        for n, part in enumerate(stem["parts"]):
            try:
                if "video" in part:
                    path = work / f"in-{stem['id']}-{n}.mp3"
                    download_audio(downloader, part["video"], path)
                else:
                    path = Path(part["path"])   # encoded once, after alignment
                    check_audio(path)
            except Exception as e:
                print(f"  {e}", flush=True)
                why = "it is not audio that can be read" if "path" in part else "the download failed (see above)"
                sys.exit(f"ERROR: Could not get the {stem['label']} stem: {why}.")
            paths.append(path)
        stem["audio"] = paths[0]
        if len(paths) > 1:
            stem["audio"] = work / f"mix-{stem['id']}.wav"
            try:
                mix_audio(paths, stem["audio"])
            except RuntimeError as e:
                print(f"  {e}", flush=True)
                sys.exit(f"ERROR: Could not mix the {stem['label']} stem.")
    release_lock()

    step(3, "Aligning the stems...")
    with separation_turn():   # alignment too wants the memory and processor to itself
        found, delays, sound, gains = align_stems(mix_path, [s["audio"] for s in stems], [s["label"] for s in stems],
                                                  request.get("match_volumes", True))
    moved = [found.to_source(t) for t in points]
    pad = start_shift(found.to_source(0.0), min(moved), sound)
    if pad > 0:
        print(f"  The song starts before the stems do; adding {pad:.3f} s of silence to their start", flush=True)
    elif pad:
        print(f"  Cutting {-pad:.3f} s of silence from the start of the stems", flush=True)

    step(4, "Packing the .mpak...")
    packed = []
    for stem, stretches, gain in zip(stems, delays, gains):
        out = work / f"{stem['id']}.m4a"
        write_stem(stem["audio"], out, pad, stretches, gain)
        packed.append((stem["id"], stem["instrument"], stem["label"], out))
    sync_bytes = mpak.json_bytes({**{k: v for k, v in sync.items() if k != "videoId"}, "recording": packed[0][0],
                                  "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                  "points": [round(t + pad, 4) for t in moved]})
    result = Path(f"{base} (custom stems).mpak")
    files = [("sync/stems.json", sync_bytes, False), (manifest["scores"][0]["path"], score_path, False),
             *((f"audio/stem-{p.name}", p, True) for *_, p in packed)]
    mpak.write_files(result, mpak.stems_only(manifest, packed, sync_bytes), files)
    shutil.rmtree(work, ignore_errors=True)
    print(f"Saved: {result}")
    print("\nDone!")


def audio_job(video_id):
    """`--audio`: a video's own audio as one AAC .m4a, copied as it is (steps: 1 download, 2 the file)."""
    import youtube_audio
    work = Path("work")
    work.mkdir(exist_ok=True)
    step(1, "Downloading the audio...", AUDIO_STEPS)
    raw = work / "source.m4a"
    try:
        download_audio(youtube_audio, video_id, raw)
    except Exception as e:
        sys.exit(f"ERROR: Audio download failed: {e}")
    release_lock()
    step(2, "Saving the file...", AUDIO_STEPS)
    out = Path(youtube_audio.file_name(video_id))
    try:
        ffmpeg(*read_args(raw), "-c", "copy", "-movflags", "+faststart", str(out.resolve()))
    except RuntimeError as e:
        out.unlink(missing_ok=True)
        sys.exit(f"ERROR: {e}")
    shutil.rmtree(work, ignore_errors=True)
    print(f"Saved: {out}")
    print("\nDone!")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--custom-stems", metavar="REQUEST", help="make a pack with the stems that this request file lists")
    ap.add_argument("--song")
    ap.add_argument("--resume", action="store_true", help="run the separation and packing again from the kept files")
    ap.add_argument("--lite", action="store_true", help="make only the lite pack: tab and YouTube sync, no audio")
    ap.add_argument("--no-stems", action="store_true", help="do not separate stems")
    ap.add_argument("--audio", action="store_true", help="--song is v<video id>: fetch that video's audio")
    args = ap.parse_args()
    deadline = float(os.environ["GPSYNC_DEADLINE"]) if os.environ.get("GPSYNC_DEADLINE") else None
    if args.custom_stems:
        return custom_job(args.custom_stems)
    if args.resume:
        return resume_stems(deadline)
    if not args.song:
        ap.error("--song is required")
    if args.audio:
        return audio_job(args.song[1:])
    song_id = int(args.song)
    if args.lite or MAX_LEVEL == levels.LITE:
        return lite_job(song_id)

    # Stems are made whenever the separator is there; without it (or when it fails) that output is skipped.
    want_stems = not args.no_stems and levels.makes(levels.AI)
    if want_stems:
        try:
            check_separator()
        except separator.StemsError as e:
            print(f"WARNING: stems skipped: {e}", flush=True)
            want_stems = False

    import sync

    work = Path("work")
    work.mkdir(exist_ok=True)
    # A step that only serves levels which are not offered is left out of the count.
    offer_backing = levels.makes(levels.BACKING)
    offer_stems = levels.makes(levels.AI)
    steps = 2 + offer_backing + offer_stems
    # The downloader does the song metadata, video points, tab, untrimmed audio and synced file in one run (sync.py --raw).
    step(1, "Fetching the tab and audio (song metadata, video points, tab, audio)...", steps)
    try:
        gp_path, mix_path, synced_by_upstream, data = run_upstream_raw(song_id, work)
    except Exception as e:
        sys.exit(f"ERROR: Audio download failed: {e}")
    artist, title, revision_id, points, video_id = data["artist"], data["title"], data["revisionId"], data["points"], data["videoId"]
    base = gp_path.stem
    print(f"  Song: {artist} - {title}\n  Latest revision: {revision_id}")
    if not points:
        sys.exit("ERROR: The source has no sync points for this song.")
    bars = check_points(gp_path, points)
    # First: it needs only the tab and sync points, so a failed audio download does not cost it.
    lite_out = Path(f"{base} (lite).mpak")
    if levels.makes(levels.LITE):
        try:
            build_lite_pack(lite_out, title=title, artist=artist, gp_path=gp_path, video_id=video_id, points=points,
                            revision_id=revision_id, categories=data.get("categories", {}), meta=data)
        except Exception as e:
            print(f"  WARNING: could not make the Level 1 pack: {e}", flush=True)
    backing_entry = choose_backing(data.get("categories", {}).get("backing", []), data) if offer_backing else None

    want_band = True
    if not offer_backing:
        want_band = False
    elif backing_entry:
        print(f"  Backing video: https://youtu.be/{backing_entry['videoId']}, points={len(backing_entry['points'])}")
    else:
        print("  WARNING: no backing video with sync points, so there is no full band/backing pack.")
        want_band = False

    backing_path = None
    if want_band:  # still under the sync lock: both downloads are YouTube requests
        step(2, "Downloading the backing video...", steps)
        backing_path = work / f"{base} (backing).mp3"
        try:
            download_audio(sync, backing_entry["videoId"], backing_path)
        except Exception as e:
            print(f"  WARNING: backing audio download failed ({e}), so there is no full band/backing pack.")
            backing_path = None
    elif offer_backing:
        step(2, "Downloading the backing video... skipped", steps)
    release_lock()

    stems = []
    if want_stems:
        step(steps - 1, "Separating stems...", steps)
        try:
            stems = separate(mix_path, work, deadline)
        except Exception as e:
            print(f"  WARNING: stems skipped: {e}", flush=True)
    elif offer_stems:
        step(steps - 1, "Separating stems... skipped", steps)

    if any(map(levels.makes, (levels.BAND, levels.BACKING, levels.AI))):
        last = "Packing the .mpak files and the Guitar Pro file..."
    else:
        last = "Saving the files..." if levels.makes(levels.LITE) else "Saving the Guitar Pro file..."
    step(steps, last, steps)
    sync_bytes = mpak.json_bytes(mpak.build_sync(points, video_id, revision_id, bars=bars))
    outputs = []

    def pack(out, stems_in, backing):
        build_pack(out, title=title, artist=artist, gp_path=gp_path, mix_path=mix_path, stems=stems_in,
                   video_id=video_id, sync_bytes=sync_bytes, backing=backing)
        outputs.append(out)

    if stems:
        pack(Path(f"{base} (AI stems).mpak"), stems, None)
    if levels.makes(levels.BAND):
        pack(Path(f"{base} (full band).mpak"), [], None)
    if backing_path:
        backing = (backing_path, backing_entry["videoId"],
                   mpak.json_bytes(mpak.build_sync(backing_entry["points"], backing_entry["videoId"], revision_id, "backing", bars)),
                   backing_label(backing_entry))
        pack(Path(f"{base} (full band + backing).mpak"), [], backing)
    gp_out = Path(f"{base}_synced.gp")
    if levels.makes(levels.GP) and synced_by_upstream.is_file():
        shutil.move(str(synced_by_upstream), gp_out)
    if gp_out.is_file():
        outputs.append(gp_out)
    made = bool(outputs)   # a lite pack alone is not what a full job was asked for
    if made and lite_out.is_file():
        outputs.append(lite_out)
    if levels.makes(levels.AI) and separator.available() and not stems:
        # The stems are missing but the separator is there: keep what a retry needs.
        save_resume(work, gp=gp_path.name, mix=mix_path.name, base=base, artist=artist, title=title,
                    revision_id=revision_id, points=points, video_id=video_id)
    else:
        shutil.rmtree(work, ignore_errors=True)
    if not made:
        sys.exit("ERROR: No output file could be made.")
    for out in outputs:
        print(f"Saved: {out}")
    print("\nDone!")


if __name__ == "__main__":
    main()
