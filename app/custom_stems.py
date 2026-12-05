"""Stems that a person supplies, as YouTube videos or audio files, in place of separated ones: what a line of the request
means, and which instrument a stem is. Stdlib only; the alignment is in align.py and the job in mpak_job.py.

A request is lines of `[name:] source`, where the source is a YouTube address or `upload:<id>` (a file sent first). The
name sets the stem's instrument and label; without one they come from the video's title or the file's name.
"""
import json
import re
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit

MAX_STEMS = 16
# Containers an uploaded file may have, by extension, and the ffmpeg demuxers they may need. Nothing else is opened: a
# playlist format, for one, would make ffmpeg read other files.
AUDIO_EXTS = ("mp3", "flac", "wav", "m4a", "mp4", "aac", "ogg", "opus", "webm", "aif", "aiff")
DEMUXERS = "mp3,flac,wav,mov,aac,ogg,matroska,aiff"

# Words that name one piece of a drum kit. Stems of these are mixed into one drum stem (combined).
PIECES = r"kick|snare|toms|(?:floor|rack) ?toms?|cymbals?|hi ?hats?|overheads?"
# instrument (SPEC section 8) -> the words that name it
WORDS = {
    "drums": r"drums?|percussion|" + PIECES,
    "bass": r"bass",
    "guitar": r"guitars?|gtr",
    "vocals": r"vocals?|voice|vox",
    "keys": r"keys|keyboards?|piano|synth|organ",
    "other": r"other|strings|orchestra",
}
LABELS = {"drums": "Drums", "bass": "Bass", "guitar": "Guitar", "vocals": "Vocals", "keys": "Keys", "other": "Other"}
YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be")
LINE = re.compile(r"^(?:(?!https?:|upload:)([^:=/]{1,40})[:=]\s*)?(.+)$", re.IGNORECASE)
UPLOAD = re.compile(r"^upload:([0-9a-f]{12})$")


class RequestError(ValueError):
    pass


def youtube_id(address):
    """The video ID of a YouTube address, or None. Only the ID is ever used, so no other address is fetched."""
    if "//" not in address:
        address = "https://" + address
    try:
        url = urlsplit(address)
        host = (url.hostname or "").lower()
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or host not in YOUTUBE_HOSTS:
        return None
    parts = url.path.strip("/").split("/")
    if host == "youtu.be":
        found = parts[0]
    elif parts[0] == "watch":
        found = parse_qs(url.query).get("v", [""])[0]
    elif parts[0] in ("shorts", "embed", "live") and len(parts) > 1:
        found = parts[1]
    else:
        return None
    return found if re.fullmatch(r"[A-Za-z0-9_-]{11}", found) else None


def parse_request(text):
    """The lines of a request: [{"given": name or None, "video": id} or {"given": ..., "upload": id}]."""
    found, seen = [], set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = LINE.match(line)
        given, source = ((m.group(1) or "").strip() or None, m.group(2).strip()) if m else (None, line)
        upload, video = UPLOAD.match(source), youtube_id(source)
        if not (upload or video):
            raise RequestError(f"Not a YouTube address or an uploaded file: {line[:120]}")
        key = upload.group(1) if upload else video
        if key in seen:
            raise RequestError(f"The same stem is listed twice: {line[:120]}")
        seen.add(key)
        found.append({"given": given, **({"upload": key} if upload else {"video": key})})
    if not found:
        raise RequestError("Give at least one stem: a YouTube address or an audio file.")
    if len(found) > MAX_STEMS:
        raise RequestError(f"At most {MAX_STEMS} stems.")
    return found


def names(text, pattern):
    """Whether `text` has one of `pattern`'s words."""
    return re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", re.sub(r"[_.\-]+", " ", text.lower())) is not None


def instrument_in(text):
    """The one instrument that `text` names, or None when it names none or several."""
    hits = [name for name, pattern in WORDS.items() if names(text, pattern)]
    return hits[0] if len(hits) == 1 else None


def video_title(video_id):
    """A video's title, from YouTube's oEmbed address. Raises OSError or ValueError."""
    address = "https://www.youtube.com/oembed?format=json&url=" + quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
    with urllib.request.urlopen(address, timeout=30) as r:
        return str(json.load(r)["title"])


def without(text, song_words):
    """`text` with the artist and song title taken out, since they may name an instrument."""
    for words in song_words:
        if words:
            text = re.sub(re.escape(words), " ", text, flags=re.IGNORECASE)
    return text


def identify(given, found_in, song_words=()):
    """(instrument, label or None) for a stem. `given` is the name on its line; `found_in` is the video's title or the file's
    name, from which `song_words` (the artist and song title) are removed first, since they may name an instrument.
    An instrument of None means it cannot be told."""
    if given:
        return instrument_in(given) or "other", given[:1].upper() + given[1:]
    return instrument_in(without(found_in, song_words)), None


def is_piece(given, found_in, song_words=()):
    """Whether a stem is named as one piece of a drum kit."""
    return names(given or without(found_in, song_words), PIECES)


def combined(stems):
    """The stems to pack, as lists of those that are mixed into each. When some are pieces of a drum kit ("piece" true),
    they and any drum stem without a name of its own become one, labelled by no one of them. Others stay alone."""
    kit = [s for s in stems if s["instrument"] == "drums"
           and (s["piece"] or (s["label"] or "Drums").lower() == "drums")]
    if len(kit) < 2 or not any(s["piece"] for s in kit):
        return [[s] for s in stems]
    out = []
    for stem in stems:
        if stem is kit[0]:
            out.append(kit)
        elif not any(stem is k for k in kit):
            out.append([stem])
    return out


def named(stems):
    """Gives each of [(instrument, label or None)] an id and a label that no other has: [(id, instrument, label)]."""
    out, ids, labels = [], {"mix", "main", "backing"}, set()
    for instrument, label in stems:
        base = label or LABELS[instrument]
        label, n = base, 1
        while label.lower() in labels:
            n += 1
            label = f"{base} {n}"
        labels.add(label.lower())
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:48] or instrument
        stem_id, n = slug, 1
        while stem_id in ids:
            n += 1
            stem_id = f"{slug}-{n}"
        ids.add(stem_id)
        out.append((stem_id, instrument, label))
    return out
