"""Builds a Music Pack (.mpak, https://github.com/cgarst/MusicPackSpec) for one song: the tab as the
score, the YouTube audio as the full mix or the stems separated from it, and the source's bar times as the sync
file. Stdlib only.
"""
import hashlib
import json
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

GENERATOR = {"name": "guitar-tab-sync-service"}
# SPEC section 4, "Pack identity": the namespace of an id derived from the primary score.
PACK_ID_NAMESPACE = uuid.UUID("03924935-9520-4f8c-91cd-ebd5f6cf57c5")
MIME = {"mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4"}
STEM_LABEL = {"vocals": "Vocals", "drums": "Drums", "bass": "Bass", "guitar": "Guitar",
              "piano": "Keys", "other": "Other"}
STEM_INSTRUMENT = {"piano": "keys"}  # the spec's suggested name; the rest are the same
_CHUNK = 1 << 20
_DATE = (1980, 1, 1, 0, 0, 0)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def played_bars(score_path):
    """How many bars a .gp score plays, repeats and alternate endings expanded (SPEC section 9.1, "Played bars"). None when
    that cannot be told: the file cannot be read, or it has jumps. The walk is the downloader's (sync.py, playback_order)."""
    try:
        with zipfile.ZipFile(score_path) as z:
            bars = ET.fromstring(z.read("Content/score.gpif")).findall("MasterBars/MasterBar")
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError):
        return None
    if not bars or any(bar.find("Directions/Jump") is not None for bar in bars):
        return None
    starts, unclosed, implicit = set(), 0, 0   # a repeat that closes without opening starts after the one before it
    for index, bar in enumerate(bars):
        repeat = bar.find("Repeat")
        if repeat is None:
            continue
        if repeat.get("start") == "true":
            starts.add(index)
            unclosed += 1
        if repeat.get("end") == "true":
            if unclosed:
                unclosed -= 1
            else:
                starts.add(implicit)
            implicit = index + 1
    played = index = steps = 0
    stack, endings, completed = [], set(), 1   # `stack`: (opening bar, pass number) of each repeat being played
    while index < len(bars):
        steps += 1
        if steps > max(100000, 128 * len(bars)):
            return None
        repeat = bars[index].find("Repeat")
        if index in starts:
            if not stack or stack[-1][0] != index:
                stack.append((index, 1))
            endings = set()
        text = bars[index].findtext("AlternateEndings")
        if text:
            endings = set(text.split())
        elif not stack:
            endings = set()
        if not endings or str(stack[-1][1] if stack else completed) in endings:
            played += 1
        if repeat is not None and repeat.get("end") == "true" and stack:
            start, current = stack.pop()
            endings = set()
            if current < int(repeat.get("count") or 2):
                stack.append((start, current + 1))
                index = start
                continue
            completed = current
        index += 1
    return played or None


def build_sync(points, video_id, revision_id, recording="mix", bars=None):
    """Sync file for a recording: the source's bare bar times in seconds (SPEC section 9.1, "Bar times"). `bars` is the number
    of bars the score plays, when known: the source can list times past the last of them, and a reader ignores a whole list
    that is longer than the score."""
    doc = {"version": 1, "recording": recording, "score": "main", "anchorType": "bar",
           "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "points": list(points)[:bars]}
    if revision_id is not None:
        doc["revisionId"] = revision_id
    if video_id:
        doc["videoId"] = video_id
    return doc


def build_manifest(*, title, artist, score_path, mix_path, stems, video_id, sync_bytes, mix_duration_ms=None, origin=None,
                   backing=None, videos=()):
    """`stems` is a list of (name, Path) in pack order. Every path is a real file, so sizes and hashes are true.
    `backing`, when given, is (Path, video_id, sync_bytes, label): a second recording (role `backing`) with a sync file of its own.
    `videos` are more recordings that are a YouTube video only, each a dict of `id`, `role`, `label`, `video_id` and `sync` (bytes).
    A `mix_path` of None leaves the mix without an audio file: with stems, which stand in for it, or as such a recording."""
    score_sha = sha256_file(score_path)
    sources = []
    if mix_path:
        mix_source = {"type": "file", "path": f"audio/{mix_path.name}", "mime": MIME.get(mix_path.suffix.lstrip("."), "audio/mpeg"),
                      "size": mix_path.stat().st_size, "sha256": sha256_file(mix_path)}
        if mix_duration_ms:
            mix_source["durationMs"] = mix_duration_ms
        sources.append(mix_source)
    if video_id:
        sources.append({"type": "youtube", "videoId": video_id})
    # The stems are the mix's stem layer (SPEC section 8): nested in it, so they share its sync and reach its YouTube
    # source through it, and a reader that supports stems plays them together by default. One that does not has only
    # the YouTube source.
    stem_layer = [{
        "id": name, "label": STEM_LABEL.get(name, name.title()),
        "stem": {"instrument": STEM_INSTRUMENT.get(name, name)},
        "sources": [{"type": "file", "path": f"audio/{path.name}", "mime": MIME.get(path.suffix.lstrip("."), "audio/mpeg"),
                     "size": path.stat().st_size, "sha256": sha256_file(path)}],
    } for name, path in stems]
    mix = {"id": "mix", "role": "original", "label": "Full mix", "sync": {"main": "sync/mix.json"}, "sources": sources}
    if stem_layer:
        mix["stems"] = stem_layer
        mix["stemsComplete"] = len(stems) == 6
    recordings = [mix]
    entries = {"sync/mix.json": {"size": len(sync_bytes), "sha256": sha256_bytes(sync_bytes)}}
    if backing:
        b_path, b_video, b_sync, b_label = backing
        b_sources = [{"type": "file", "path": f"audio/{b_path.name}", "mime": MIME.get(b_path.suffix.lstrip("."), "audio/mpeg"),
                      "size": b_path.stat().st_size, "sha256": sha256_file(b_path)}]
        if b_video:
            b_sources.append({"type": "youtube", "videoId": b_video})
        recordings.append({"id": "backing", "role": "backing", "label": b_label, "sync": {"main": "sync/backing.json"},
                           "sources": b_sources})
        entries["sync/backing.json"] = {"size": len(b_sync), "sha256": sha256_bytes(b_sync)}
    for v in videos:
        path = f"sync/{v['id']}.json"
        recordings.append({"id": v["id"], "role": v["role"], "label": v["label"], "sync": {"main": path},
                           "sources": [{"type": "youtube", "videoId": v["video_id"]}]})
        entries[path] = {"size": len(v["sync"]), "sha256": sha256_bytes(v["sync"])}
    score = {"id": "main", "path": f"score/{score_path.name}", "format": "gp", "name": score_path.name,
             "sha256": score_sha, "size": score_path.stat().st_size}
    if origin:  # SPEC section 6.4: where the score came from, a label for people; left out when unknown
        score["origin"] = origin
    song = {k: v for k, v in (("title", title), ("artist", artist)) if v}
    return {
        "format": "mpak", "version": 1, "id": str(uuid.uuid5(PACK_ID_NAMESPACE, score_sha)),
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "generator": GENERATOR,
        "song": song,
        "scores": [score],
        "recordings": recordings,
        "entries": entries,
    }


def json_bytes(doc):
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_files(out_path, manifest, files):
    """Writes a pack: the manifest first, then `files`, each (archive name, bytes or Path, whether to store it)."""
    tmp = Path(str(out_path) + ".part")
    with zipfile.ZipFile(tmp, "w", allowZip64=True) as zf:
        for name, data, store in [("manifest.json", json_bytes(manifest), False), *files]:
            info = zipfile.ZipInfo(name, _DATE)
            info.compress_type = zipfile.ZIP_STORED if store else zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            if isinstance(data, bytes):
                zf.writestr(info, data)
                continue
            size = data.stat().st_size
            with open(data, "rb") as src, zf.open(info, "w", force_zip64=size >= (1 << 31)) as dst:
                while chunk := src.read(_CHUNK):
                    dst.write(chunk)
    tmp.replace(out_path)


def write_mpak(out_path, manifest, sync_bytes, score_path, mix_path, stems, backing=None, videos=()):
    """Manifest first, audio Stored (it is already compressed), the rest Deflated. ZIP64 only when a file needs it."""
    files = [("sync/mix.json", sync_bytes, False)]
    if backing:
        files.append(("sync/backing.json", backing[2], False))
    files += [(f"sync/{v['id']}.json", v["sync"], False) for v in videos]
    files.append((f"score/{score_path.name}", score_path, False))
    if mix_path:
        files.append((f"audio/{mix_path.name}", mix_path, True))
    files += [(f"audio/{p.name}", p, True) for _, p in stems]
    if backing:
        files.append((f"audio/{backing[0].name}", backing[0], True))
    write_files(out_path, manifest, files)


def stems_only(manifest, stems, sync_bytes):
    """The manifest of a pack with supplied stems, made from the full band pack's `manifest`: its song and score, and the
    stems in place of its recordings, so neither the full mix nor its YouTube video is in it. `stems` is a list of
    (id, instrument, label, Path), all on one timeline, whose sync file is `sync_bytes`. With no recording they were split
    from (SPEC section 8, "Stems with no mix"), the first holds the sync that the others share."""
    recordings = []
    for stem_id, instrument, label, path in stems:
        rec = {"id": stem_id, "role": "stem", "label": label, "stem": {"instrument": instrument},
               "sources": [{"type": "file", "path": f"audio/stem-{path.name}",
                            "mime": MIME.get(path.suffix.lstrip("."), "audio/mpeg"),
                            "size": path.stat().st_size, "sha256": sha256_file(path)}]}
        if recordings:
            rec["syncFrom"] = recordings[0]["id"]
        else:
            rec["sync"] = {"main": "sync/stems.json"}
        recordings.append(rec)
    return {**manifest, "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "generator": GENERATOR,
            "recordings": recordings,
            "entries": {"sync/stems.json": {"size": len(sync_bytes), "sha256": sha256_bytes(sync_bytes)}}}
