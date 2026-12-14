#!/usr/bin/env python3
"""Request handlers and job runner for the Guitar Pro sync service.

server.py serves HTTP and calls `dispatch(command, params, headers)` for each request. The commands (COMMANDS):
    index | start | job | stop | delete | make | delete-all | custom | custom-start | api-delete | api-stop
    | api-retry-stems | api-make | api-stem-upload | api-custom-stems | api-create | api-list | api-job | api-file
    | api-search | api-audio | health | openapi | opensearch
From a shell this file also runs the housekeeping and background commands:
    recover          fail jobs left unfinished by a previous container
    sweep            delete expired files and jobs (FILE_TTL_MINUTES, JOB_TTL_MINUTES)
    run <job-id>     the detached runner that executes mpak_job.py for one job
    lite <job-id>    the detached runner that adds the lite pack to a done job
    add <job-id>     the detached runner that downloads a done job's song again to add the outputs it lacks
    custom <job-id>  the detached runner that makes a pack with supplied stems for a done job

Stdlib only. Job state lives in $DATA_DIR/jobs/<id>/{job.json,log.txt,out/}.
"""
import calendar
import shutil
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
import urllib.error
import urllib.request
import zipfile
from urllib.parse import quote, unquote, urlparse

import custom_stems
import levels
import on_android
import platform_compat
import sources
import stems
from levels import MAX_LEVEL, ONLY_LEVEL

DATA = Path(os.environ.get("DATA_DIR", "/data"))
JOBS = DATA / "jobs"
UPSTREAM = Path(os.environ.get("UPSTREAM_DIR", "/opt/upstream"))
PYTHON = os.environ.get("UPSTREAM_PYTHON", "/opt/venv/bin/python")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
# Where a proxy mounts the service ("/gpsync" for a public address ending in /gpsync), without scheme or host.
PUBLIC_PREFIX = urlparse(PUBLIC_BASE).path.rstrip("/")
OPEN_TEMPLATE = os.environ.get("OPEN_LINK_TEMPLATE", "")
# The name of the app the link opens; the button reads "Open in <name>" ("Open" when there is no name).
OPEN_APP_NAME = os.environ.get("OPEN_LINK_LABEL", "").strip()
OPEN_LABEL = f"Open in {OPEN_APP_NAME}" if OPEN_APP_NAME else "Open"
# Separating a song takes minutes on a CPU, so MPAK jobs get their own limit.
MPAK_TIMEOUT = int(os.environ.get("MPAK_JOB_TIMEOUT", "3600"))
# Optional access token. Empty = open, as before. When set, every request must present it (see authorized()).
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()
COOKIE = "gpsync_token"
# Set by the desktop app (desktop/): the pages then add what only makes sense there.
DESKTOP = os.environ.get("GPSYNC_DESKTOP") == "1"

ID_RE = re.compile(r"^(?:\d{1,9}-[0-9a-f]{6}|v[A-Za-z0-9_-]{11})$")   # a song's job, or a video's audio job
AUDIO_STEPS = 2   # mpak_job.py prints [n/2] for an audio job
STEPS = 4   # mpak_job.py prints [n/4], or fewer steps when not every level is offered
LITE_STEPS = 2   # and [n/2] for a lite download
LITE_SKIPPED = "skipped in a Level 1 download"   # why a lite job lacks the other outputs
SEARCH_TIMEOUT = 90   # seconds a video search may take
FULL_BAND, CUSTOM = "(full band).mpak", "(custom stems).mpak"
AI_STEMS = ("(AI stems).mpak", "(stems).mpak")   # the second: the name in jobs made before the rename
UPLOAD_COMMAND = "api-stem-upload"   # the one command whose body is a file (server.py streams it)
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "1024") or 1024) << 20
UPLOADS = "uploads"   # in a job's folder: audio files sent for its custom stems, each in a folder named by its id
CUSTOM_REQUEST = "custom.json"   # in a job's folder: what its custom stems run was asked for


# --------------------------------------------------------------------------- #
# Request context and response helpers
# --------------------------------------------------------------------------- #
# server.py runs each request on its own thread. `dispatch` fills this in; the handlers read the request with param() and
# header() and answer with emit(), which stores the response here for the server to send.
_ctx = threading.local()


def download_label(name):
    """A download button's text: the file type, not the file name."""
    ext = name.rsplit(".", 1)[-1].upper() if "." in name else ""
    if ext == "MPAK" and "(lite)" in name:
        return "Level 1 MPAK"
    if ext == "MPAK" and "(custom stems)" in name:
        return "MPAK with Custom Stems"
    if ext == "MPAK" and name.endswith(AI_STEMS):
        return "MPAK with AI Stems"
    if ext == "MPAK" and "(full band + backing)" in name:
        return "MPAK with Full Band + Backing"
    if ext == "MPAK" and "(full band)" in name:
        return "MPAK with Full Band"
    return ext or name


def emit(body, status=200, ctype="application/json", headers=()):
    """Set the response: `body` is a dict/list (JSON), text, bytes, or a Path (a file, streamed by the server).
    `headers` are "Name: value" lines."""
    if isinstance(body, (dict, list)):
        body = json.dumps(body, indent=2)
    if isinstance(body, str):
        body = body.encode()
    length = body.stat().st_size if isinstance(body, Path) else len(body)
    # RFC 8631: every response says where the API description is, so a client that gets a 401 can still find it. The
    # target is a path (never a host) that includes the proxy prefix, so it stays on the origin the client used.
    lines = [f"Content-Type: {ctype}", f"Content-Length: {length}",
             # Both relations on one Link line.
             f'Link: <{PUBLIC_PREFIX}/openapi.json>; rel="service-desc"; type="application/json", '
             f'<{PUBLIC_PREFIX}/opensearch.xml>; rel="search"; type="application/opensearchdescription+xml"',
             *headers, *getattr(_ctx, "set_cookie", ())]
    _ctx.response = (status, lines, body)


# A browser page (the app's web build) can read a response header only when it is listed here: Link finds the API
# description, Content-Disposition names a downloaded file.
CORS = ["Access-Control-Allow-Origin: *", "Access-Control-Expose-Headers: Link, Content-Disposition"]


def api_headers():
    return [*CORS, "Cache-Control: no-store"]


def api_error(status, message):
    emit({"error": message}, status, headers=api_headers())


def public_url(path):
    base = PUBLIC_BASE
    if not base:
        proto = header("X-Forwarded-Proto") or "http"
        base = f"{proto}://{header('Host') or 'localhost'}"
    return base + path


def file_sig(job_id):
    """Signature that lets one job's file be fetched without the token (the link in `file_url` / `open_url`, which another
    app opens with no way to send a header). It covers that file only and changes when the token does."""
    return hmac.new(AUTH_TOKEN.encode(), f"file:{job_id}".encode(), hashlib.sha256).hexdigest()[:32]


def presented_tokens():
    """Every token the request carries: `token=<token>` in the URL (or form), and the cookie a page sets after a valid
    `?token=`. A token in a header (Authorization) is not accepted."""
    found = [param("token")]
    for part in header("Cookie").split(";"):
        name, _, val = part.strip().partition("=")
        if name == COOKIE:
            found.append(unquote(val))
    return [t for t in found if t]


def authorized(command):
    if not AUTH_TOKEN:
        return True
    if any(hmac.compare_digest(t.encode(), AUTH_TOKEN.encode()) for t in presented_tokens()):
        return True
    if command == "api-file":
        job_id = param("id")
        return bool(ID_RE.match(job_id)) and hmac.compare_digest(param("sig").encode(), file_sig(job_id).encode())
    return False


def deny(command):
    """401. The token goes in the URL (`token=<token>`); a page needs it once, then keeps a cookie."""
    if command.startswith("api-"):
        return emit({"error": "A token is required: add token=<token> to the request."}, 401,
                    headers=["Cache-Control: no-store", *CORS])
    emit("Open the page with ?token=<token>.", 401, "text/plain; charset=utf-8", ["Cache-Control: no-store", *CORS])


def param(name):
    """A query-string or form value of the current request, stripped; empty when absent."""
    return getattr(_ctx, "params", {}).get(name, "").strip()


def header(name):
    """A header of the current request (any case); empty when absent."""
    return getattr(_ctx, "headers", {}).get(name.lower(), "")


# --------------------------------------------------------------------------- #
# Job store
# --------------------------------------------------------------------------- #
def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def seconds_between(start, end=None):
    """Whole seconds between two job timestamps (end defaults to now)."""
    if not start:
        return None
    parse = lambda t: calendar.timegm(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ"))
    return max(0, parse(end or now()) - parse(start))


def fmt_duration(sec):
    if sec is None:
        return ""
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s"


def normalize_song(raw):
    """A song ID or song page URL -> numeric ID string, else None."""
    return sources.source().parse(raw)


def search_songs(query, size=10):
    """The source's own search: [{song, artist, title, url}], best match first."""
    return sources.source().search(query, size)


class NeedsConfirmation(Exception):
    """Search text matched songs, and the caller has not said which one (or that the first will do)."""

    def __init__(self, query, matches):
        super().__init__(query)
        self.query, self.matches = query, matches


def search_error(e):
    return f"Search failed: {sources.rate_limit(e) or getattr(e, 'reason', e)}"


def resolve_song(raw, first=False):
    """What the person typed -> (song id, matched or None, error). An ID or URL is used as is. Search text is looked up on
    the source, and no job starts from it until the caller has seen the artist and title: NeedsConfirmation carries the
    matches, and `first` takes the first one without asking."""
    raw = raw.strip()
    song = normalize_song(raw)
    if song:
        return song, None, None
    if not raw:
        return None, None, "Provide a song ID, URL or search text (e.g. 23063 or johann sebastian bach bourre in e minor)."
    try:
        hits = search_songs(raw, 5)
    except (urllib.error.URLError, OSError, ValueError, sources.SourceError) as e:
        return None, None, search_error(e)
    if not hits:
        return None, None, f"No song matches \"{raw}\"."
    if not first:
        raise NeedsConfirmation(raw, hits)
    return hits[0]["song"], {"query": raw, "artist": hits[0]["artist"], "title": hits[0]["title"]}, None


def delete_job(job_id):
    """Remove a finished or failed job with its log and files. Returns an error message, or None when it is gone."""
    job = read_job(job_id)
    if not job:
        return "No such job"
    if job["status"] in ("queued", "running"):
        return "The job is still running; stop it first."
    shutil.rmtree(JOBS / job["id"], ignore_errors=True)
    return None


STOP = "stop"          # a file in the job's folder: its runner is asked to stop
STOP_WAIT = 15         # seconds a stop request waits for the runner


def stop_requested(job_id):
    return (JOBS / job_id / STOP).exists()


def stop_job(job_id):
    """Ask a queued or running job's runner to stop and wait a moment for it. Returns an error message, or None when the request
    was made. A file carries the request, so it works the same on every system (Windows has no signal to send)."""
    job = read_job(job_id)
    if not job:
        return "No such job"
    if job["status"] not in ("queued", "running"):
        return f"Job is {job['status']}; there is nothing to stop"
    (JOBS / job["id"] / STOP).touch()
    if on_android.ENABLED:
        on_android.stop_queued(job["id"])
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline:
        job = read_job(job_id)
        if not job or job["status"] not in ("queued", "running"):
            break
        time.sleep(0.1)
    return None


def read_job(job_id):
    if not ID_RE.match(job_id or ""):
        return None
    try:
        return json.loads(_while_busy(lambda: (JOBS / job_id / "job.json").read_text()))
    except (OSError, ValueError):
        return None


def _while_busy(action):
    """Windows refuses to read or replace a file for the moment another process is replacing or reading it; try again."""
    for attempt in range(20):
        try:
            return action()
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def write_job(job):
    d = JOBS / job["id"]
    tmp = d / "job.json.tmp"
    tmp.write_text(json.dumps(job))
    _while_busy(lambda: os.replace(tmp, d / "job.json"))


def all_jobs():
    jobs = []
    if JOBS.is_dir():
        for d in JOBS.iterdir():
            j = read_job(d.name)
            if j:
                jobs.append(j)
    return sorted(jobs, key=lambda j: j["created"], reverse=True)


def code_version():
    """Identifies the code that makes a job's files: this service's own source plus the installed upstream release. A finished
    job is reused only when it was made by the same version, so after an update the same song runs again."""
    h = hashlib.sha1()
    for f in sorted(Path(__file__).resolve().parent.glob("*.py")):
        h.update(f.name.encode() + f.read_bytes())
    try:
        h.update((UPSTREAM / ".release").read_bytes())
    except OSError:
        pass
    return h.hexdigest()[:10]


_create_lock = threading.Lock()


def create_job(song, force=False, matched=None, name=None, lite=False, no_stems=False):
    """Return (job, created). Reuses a queued/running job, or a done one made by the current code, for the same song. A lite
    job never stands in for a full one; a done full job serves a lite request, and has the lite pack added to it first when
    it has none made by the current code (`created` is then true: work was started).
    A job told to skip stems never serves a request that wants them.
    Serialized, so two requests for the same song at once start one job."""
    lite = (lite and levels.offers(levels.LITE)) or MAX_LEVEL == levels.LITE
    no_stems = no_stems and not ONLY_LEVEL
    with _create_lock:
        return _create_job(song, force, matched, name, lite, no_stems)


def _create_job(song, force, matched, name=None, lite=False, no_stems=False):
    version = code_version()
    if not force:
        for j in all_jobs():
            if j["song"] == song and j["status"] in ("queued", "running", "done"):
                if j["status"] == "done" and (j.get("code") != version
                                              or not (JOBS / j["id"] / "out" / j.get("file", "")).is_file()):
                    continue
                if j.get("only_level") not in (None, ONLY_LEVEL):
                    continue   # made as the one download of another level
                if ONLY_LEVEL and j["status"] == "done" and not has_output(j, 3 if ONLY_LEVEL == levels.CUSTOM else ONLY_LEVEL):
                    continue
                if j.get("lite"):
                    if not lite:
                        continue
                elif j.get("max_level", levels.AI) < min(MAX_LEVEL, levels.AI) and not lite:
                    continue   # made under a lower limit, so it lacks outputs that are offered now
                elif j.get("no_stems") and not (lite or no_stems):
                    continue
                elif lite and not (j["status"] == "done" and any(n.endswith("(lite).mpak") for n in j.get("files") or [])):
                    continue
                return j, False
        if lite:
            for j in all_jobs():
                if (j["song"] == song and j["status"] == "done" and not (j.get("lite") or j.get("purged"))
                        and (JOBS / j["id"] / "out" / j.get("file", "")).is_file()):
                    if j.get("lite_code") == version and any(n.endswith("(lite).mpak") for n in j.get("files") or []):
                        return j, False
                    start_adding(j, 1, version)
                    return j, True
    job_id = f"{song}-{secrets.token_hex(3)}"
    (JOBS / job_id / "out").mkdir(parents=True)
    job = {"id": job_id, "song": song, "status": "queued", "created": now(), "code": version}
    if lite:
        job["lite"] = True
    elif no_stems:
        job["no_stems"] = True
    if MAX_LEVEL < levels.AI and not lite:
        job["max_level"] = MAX_LEVEL
    if ONLY_LEVEL:
        job["only_level"] = ONLY_LEVEL
    if name:
        job["name"] = name  # a retry keeps the failed job's "artist - title" until the new log has its own
    if matched:
        job["matched"] = matched  # what search text was resolved to, so the caller can check it
    write_job(job)
    spawn_runner("run", job_id)
    return job, True


def audio_offered():
    """Whether a video's audio can be fetched on its own: not where the service downloads no audio at all."""
    return MAX_LEVEL > levels.LITE


def is_audio(job):
    return job.get("kind") == "audio"


def create_audio_job(video, force=False):
    """Return (job, created) for a video's audio. A video has one job: it is reused while it waits, runs or has its file,
    and otherwise replaced."""
    job_id = f"v{video}"
    with _create_lock:
        job = read_job(job_id)
        if job:
            busy = job["status"] in ("queued", "running")
            has_file = job["status"] == "done" and not job.get("purged") and (JOBS / job_id / "out" / job.get("file", "")).is_file()
            if busy or (has_file and not force):
                return job, False
        shutil.rmtree(JOBS / job_id, ignore_errors=True)
        (JOBS / job_id / "out").mkdir(parents=True)
        job = {"id": job_id, "song": job_id, "kind": "audio", "video": video, "status": "queued", "created": now(),
               "code": code_version()}
        write_job(job)
        spawn_runner("run", job_id)
    return job, True


def video_url(video):
    return f"https://www.youtube.com/watch?v={video}"


def search_videos(query):
    """YouTube's matches for the search text (youtube_audio.search). Raises RuntimeError."""
    if on_android.ENABLED:
        import youtube_audio
        try:
            return youtube_audio.search(query)
        except Exception as e:
            raise RuntimeError(str(e)) from e
    cmd = [PYTHON, str(Path(__file__).resolve().with_name("youtube_audio.py")), query]
    try:
        run = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=child_env(), timeout=SEARCH_TIMEOUT)
        if run.returncode:
            lines = run.stderr.decode(errors="replace").strip().splitlines()
            raise RuntimeError(lines[-1] if lines else f"exit code {run.returncode}")
        return json.loads(run.stdout)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("it took too long") from e
    except (OSError, ValueError) as e:
        raise RuntimeError(str(e)) from e


_runners = []   # the runner processes this process started and that are still alive


def spawn_runner(command, job_id):
    """Start a detached runner (`run`, `stems`, `lite` or `add`) for a job."""
    if on_android.ENABLED:
        return on_android.spawn(command, job_id)
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), command, job_id],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _runners.append(proc)

    def reap():   # the server lives on: reap the runner when it exits
        proc.wait()
        _runners.remove(proc)

    threading.Thread(target=reap, daemon=True).start()


def stop_runners():
    """End every running job with its downloads: for the desktop app, which must leave nothing behind when it quits."""
    procs = list(_runners)
    for proc in procs:
        platform_compat.kill_tree(proc, signal.SIGTERM)   # the runner passes this on to the job's own process group
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            platform_compat.kill_tree(proc)


def child_deadline():
    """When a job's process should give up on a separation: a little before the job itself is killed."""
    return time.time() + MPAK_TIMEOUT - min(30, MPAK_TIMEOUT / 4)


class Stopped(Exception):
    """Someone pressed Stop."""


def run_child(cmd, cwd, log, env, timeout, on_tick=None, should_stop=None, waiting=None):
    """Run a job's process and wait for it. At the timeout, or once `should_stop` answers true, it and everything it started are
    killed and TimeoutExpired or Stopped is raised. `on_tick` is called about twice a second while it runs. Time during which
    the file `waiting` exists (the job is waiting its turn to separate) does not count toward the timeout."""
    if on_android.ENABLED:
        return on_android.run_child(cmd, cwd, log, env, timeout, on_tick, should_stop, waiting)
    child = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                             start_new_session=True)

    def stop(*_):
        platform_compat.kill_tree(child)
        sys.exit(1)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
    deadline = time.monotonic() + timeout
    seen = time.monotonic()
    try:
        while True:
            try:
                return child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if on_tick:
                    on_tick()
                current = time.monotonic()
                if waiting and waiting.exists():
                    deadline += current - seen
                seen = current
                if should_stop and should_stop():
                    raise Stopped()
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        platform_compat.kill_tree(child)   # does nothing when it has already ended
        try:
            child.wait(timeout=10)   # gone before anyone removes its files
        except subprocess.TimeoutExpired:
            pass


def read_log(job_id):
    try:
        return (JOBS / job_id / "log.txt").read_text(errors="replace")
    except OSError:
        return ""


def parse_log(text):
    steps = re.findall(r"\[(\d)/(\d)\]", text)
    m = re.search(r"Song: (.+)", text)
    return {
        "step": int(steps[-1][0]) if steps else 0,
        "steps": int(steps[-1][1]) if steps else None,
        "name": m.group(1).strip() if m else None,
    }


def _plain(s):
    """A step title or stage without its parenthetical notes, e.g. "(untrimmed)" or "(no audio)"."""
    return re.sub(r"\s*\([^)]*\)", "", s).strip()


def progress_of(text):
    """What a running job is doing now: {step, steps, name, stage, percent}, read from the end of its log. `name` is the step's
    title; `stage` is the latest thing it printed (the separator's "Separating 56%", a download's "[download] 61.6% ..."), with its
    percentage taken out into `percent` (null when the line has none)."""
    heads = list(re.finditer(r"\[(\d)/(\d)\] ([^\n]*)", text))
    if not heads:
        return None
    last = heads[-1]
    tail = [x.strip() for x in re.split(r"[\r\n]+", text[last.end():]) if x.strip()]
    line = tail[-1] if tail else ""
    pct = re.findall(r"(\d+(?:\.\d+)?)%", line)
    name = _plain(last.group(3)).rstrip(".")
    if line.startswith("[download]") or not line:
        stage = name  # a tool's own progress line: the step's title says what it is
    else:
        stage = _plain(re.sub(r"\s*\d+(?:\.\d+)?%\s*", " ", line)) or name
    return {"step": int(last.group(1)), "steps": int(last.group(2)), "name": name, "stage": stage,
            "percent": float(pct[0]) if pct else None}


LEVELS = (  # an `all` job's outputs, worst to best: (level, what it is, kind, file-name marker)
    (1, "Music Pack with YouTube sync that needs a connection to play", "MPAK with YouTube Only", "(lite).mpak"),
    (2, "Guitar Pro file with the full band audio embedded", "GP", "_synced.gp"),
    (3, "Music Pack with the full band audio embedded", "MPAK with Full Band", "(full band).mpak"),
    (4, "Music Pack with the full band and backing as two recordings", "MPAK with Full Band + Backing", "(full band + backing).mpak"),
    (5, "Music Pack with the six AI separated stems", "MPAK with AI Stems", AI_STEMS),
)
KINDS = {level: kind for level, _, kind, _ in LEVELS}


# What a caller may ask for with `output`: value -> (level, name). "best" is the default: the highest level the job made.
OUTPUTS = {value: (level, name) for value, level, name in (
    ("stems", 5, "Music Pack with stems"), ("backing", 4, "Music Pack with full band and backing"),
    ("band", 3, "Music Pack with full band"), ("gp", 2, "Guitar Pro file"),
    ("lite", 1, "Music Pack" if ONLY_LEVEL else "Level 1 Music Pack"))
    if levels.offers(level)}
DEFAULT_OUTPUT = "best"


def one_of(values):
    """"a", "a or b", "a, b or c"."""
    return " or ".join(filter(None, [", ".join(values[:-1]), *values[-1:]]))


OUTPUT_ERROR = f"output must be {one_of([DEFAULT_OUTPUT, *OUTPUTS])}."


def level_of(name):
    """The level of a job's file. A name of no known kind counts as the highest."""
    if name.endswith(CUSTOM):
        return levels.CUSTOM
    return next((level for level, _, _, marker in LEVELS if name.endswith(marker)), levels.CUSTOM)


def offered_files(job):
    """The files of a done job that are offered, best first."""
    names = job.get("files") or [job.get("file")]
    if is_audio(job):
        return [n for n in names if n]
    return [n for n in names if n and levels.offers(level_of(n))]


def unnumbered(text):
    """`text` for the screen: with ONLY_LEVEL set, without the level numbers that logs and errors carry."""
    if not (ONLY_LEVEL and text):
        return text
    return re.sub(r"Level \d", "the file", re.sub(r"(?:the )?Level \d pack", "the pack", text))


def requested_output():
    """The `output` of this request ("best" when none is sent), or None when it is not one of the choices."""
    value = param("output") or DEFAULT_OUTPUT
    return value if value == DEFAULT_OUTPUT or value in OUTPUTS else None


def skip_reasons(text):
    """Why a job lacks an output, from its log: {level: reason}. The latest line wins: a later attempt adds newer ones."""
    found = []   # (position, level, reason)
    for level, pattern in ((5, r"stems skipped: ([^\n]*)"),
                           (4, r"WARNING: (no backing video[^\n]*|backing audio download failed[^\n]*)"),
                           (2, r"WARNING: could not make the Guitar Pro file: ([^\n]*)"),
                           (1, r"WARNING: could not make the (?:Level 1|lite) pack: ([^\n]*)")):
        found += [(m.start(), level, m.group(1)) for m in re.finditer(pattern, text)]
    found += [(m.start(), int(m.group(1)), m.group(2)) for m in re.finditer(r"WARNING: could not make Level (\d): ([^\n]*)", text)]
    return {level: reason.strip().rstrip(".") for _, level, reason in sorted(found)}


def source_url(song):
    """The source's page for a song, or None when the source's address is unknown."""
    try:
        return sources.source().song_url(song)
    except sources.SourceError:
        return None


def job_file_url(job_id, name=None):
    """The address of a job's file; the main one when no name is given."""
    u = public_url(f"/api/job/file?id={job_id}")
    if name:
        u += f"&name={quote(name, safe='')}"
    return u + (f"&sig={file_sig(job_id)}" if AUTH_TOKEN else "")


def view(job, output=DEFAULT_OUTPUT):
    """Public representation of a job (API and pages). `output` picks the file that `file`, `file_url` and `open_url` name; a
    done job that could not make that one reads as failed to this caller, never as done with some other file."""
    info = parse_log(read_log(job["id"]))
    v = {
        "id": job["id"], "song": job["song"], "status": job["status"],
        "name": job.get("name") or info["name"],
        "step": info["step"], "steps": (LITE_STEPS if job.get("lite") or adding_level(job) == 1
                                        else info["steps"] or (AUDIO_STEPS if is_audio(job) else STEPS)),
        "created": job["created"], "started": job.get("started"), "finished": job.get("finished"),
        "error": job.get("error"),
        # Run time (elapsed so far while running) and time spent waiting in the queue.
        "duration_seconds": seconds_between(job.get("started"), job.get("finished")),
        "queued_seconds": seconds_between(job["created"], job.get("started")),
        "output": output,
        "status_url": public_url(f"/api/job?id={job['id']}" + ("" if output == DEFAULT_OUTPUT else f"&output={output}")),
        "page_url": public_url(f"/job?id={job['id']}"),
    }
    src = video_url(job["video"]) if is_audio(job) else source_url(job["song"])
    if src:
        v["source_url"] = src
    if job.get("matched"):
        v["matched"] = job["matched"]
    if job.get("lite"):
        v["lite"] = True
    if job.get("stopped"):
        v["stopped"] = job["stopped"]
    if job["status"] == "running":
        v["progress"] = progress_of(read_log(job["id"]))
    if job["status"] == "done" and job.get("purged"):
        v["purged"] = job["purged"]   # the files were deleted (FILE_TTL_MINUTES); start the song again to get them
    elif job["status"] == "done" and is_audio(job):
        names = offered_files(job)
        if names:
            v.update(audio=True, file=names[0], file_url=job_file_url(job["id"]))
            v["files"] = [{"name": names[0], "file_url": v["file_url"]}]
    elif job["status"] == "done":
        def url_of(name, first):
            return job_file_url(job["id"], None if first else name)
        names = offered_files(job)
        file_url = url_of(names[0], True) if names else None
        v["audio"] = job.get("audio", True)
        if names:
            v.update(file=names[0], file_url=file_url)
        # Every file of the job; the first is the main one (`file`, `file_url`).
        v["files"] = [{"name": n, "file_url": url_of(n, i == 0)} for i, n in enumerate(names)]
        # The outputs in level order, each available or not, with the reason when it is not.
        why = skip_reasons(read_log(job["id"]))
        by_name = {f["name"]: f for f in v["files"]}
        v["outputs"] = []
        for level, what, kind, marker in LEVELS:
            if not levels.offers(level):
                continue
            f = next((f for n, f in by_name.items() if n.endswith(marker)), None)
            o = {"level": level, "title": kind if ONLY_LEVEL else f"Level {level}", "description": what, "available": bool(f),
                 "can_make": can_make(job, level)}
            if f:
                o.update(name=f["name"], file_url=f["file_url"])
            else:
                o["reason"] = why.get(level) or (LITE_SKIPPED if job.get("lite") and not ONLY_LEVEL else "not made")
            v["outputs"].append(o)
        v["can_retry_stems"] = can_retry_stems(job)
        v["can_add_custom_stems"] = can_add_custom(job)
        custom = next((f for n, f in by_name.items() if n.endswith(CUSTOM)), None)
        if custom:
            v["custom_stems"] = custom
        if job.get("custom_error") and MAX_LEVEL == levels.CUSTOM:
            v["custom_stems_error"] = job["custom_error"]
        if output != DEFAULT_OUTPUT:
            level, label = OUTPUTS[output]
            chosen = next(o for o in v["outputs"] if o["level"] == level)
            if not chosen["available"]:
                v.pop("file", None)
                v.pop("file_url", None)
                v.update(status="failed", error=f"No {label}: {chosen['reason']}")
                return v
            v.update(file=chosen["name"], file_url=chosen["file_url"])
            file_url = chosen["file_url"]
        if OPEN_TEMPLATE and file_url:
            v["open_url"] = (OPEN_TEMPLATE.replace("{url_raw}", file_url)
                             .replace("{url}", quote(file_url, safe="")))
    return v


# --------------------------------------------------------------------------- #
# Runner (detached; one sync at a time)
# --------------------------------------------------------------------------- #
def proxy_env(environ=None):
    """Environment variables that send a job's YouTube traffic through YOUTUBE_PROXY_URL (a residential proxy, since YouTube
    blocks datacenter addresses). yt-dlp and requests read HTTP(S)_PROXY. The tab source is listed in NO_PROXY so it is
    reached directly, and stems.py takes the proxy away again for the model download. Empty when no proxy is set."""
    environ = os.environ if environ is None else environ
    proxy = environ.get("YOUTUBE_PROXY_URL", "").strip()
    if not proxy:
        return {}
    direct = ["localhost", "127.0.0.1", "::1"]
    try:
        direct.append(urlparse(sources.SOURCES["default"].base_url).hostname or "")
    except sources.SourceError:
        pass
    no_proxy = ",".join(dict.fromkeys(h for h in direct if h))
    return {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "NO_PROXY": no_proxy, "no_proxy": no_proxy}


WAITING = "waiting"   # a file in a job's folder while it waits its turn to separate


def job_env():
    """The environment of a job's process. It (yt-dlp, ffmpeg, upstream code) has no use for the access token."""
    # DATA_DIR in full: the process runs in the job's folder, and the separation lock and model are found through it.
    return {**{k: v for k, v in os.environ.items() if k != "AUTH_TOKEN"}, "PYTHONUNBUFFERED": "1",
            "DATA_DIR": str(DATA.resolve())}


def child_env():
    """job_env for a process that downloads from YouTube."""
    return {**job_env(), **proxy_env()}


def run_download(job, args, cwd, header=None):
    """Run mpak_job.py for a job's song in `cwd`, once it is this job's turn to download: the job is `running` from then on.
    Returns (exit code, error, stopped). `header` is a line that starts this run's part of the log."""
    d = JOBS / job["id"]
    env = child_env()
    lite = "--lite" in args   # downloads nothing from YouTube, so it does not wait its turn
    with open(DATA / "sync.lock", "a+") as lock:
        while not (lite or platform_compat.try_lock(lock)):  # queue behind any running sync
            if stop_requested(job["id"]):
                return None, None, True
            time.sleep(0.5)
        if stop_requested(job["id"]):
            if not lite:
                platform_compat.unlock(lock)
            return None, None, True
        job.update(status="running", started=now())
        write_job(job)
        rc, error, stopped = None, None, False
        # The child asks for the lock to be let go, by creating this file, once the downloads are done, so the minutes
        # spent separating do not hold up other jobs. It gives up on a separation a little before the timeout, so that
        # the other outputs are still packed.
        release, waiting = d / "release-lock", (d / WAITING).resolve()
        release.unlink(missing_ok=True)
        waiting.unlink(missing_ok=True)
        held = [not lite]

        def let_go():
            if held[0] and release.exists():
                platform_compat.unlock(lock)
                held[0] = False

        cmd = [PYTHON, str(Path(__file__).resolve().with_name("mpak_job.py")), "--song", job["song"], *args]
        env.update(GPSYNC_LOCK_RELEASE=str(release.resolve()), GPSYNC_WAITING=str(waiting),
                   GPSYNC_DEADLINE=str(child_deadline()))
        with open(d / "log.txt", "ab", buffering=0) as log:
            if header:
                log.write(f"\n--- {header} ---\n".encode())
            try:
                rc = run_child(cmd, cwd, log, env, MPAK_TIMEOUT, on_tick=let_go,
                               should_stop=lambda: stop_requested(job["id"]), waiting=waiting)
            except Stopped:
                stopped = True
            except subprocess.TimeoutExpired:
                error = f"Timed out after {MPAK_TIMEOUT}s"
        release.unlink(missing_ok=True)
        waiting.unlink(missing_ok=True)
        stems.remove_temporary(Path(cwd) / "work")
        if held[0]:
            platform_compat.unlock(lock)
    return rc, error, stopped


def run(job_id):
    job = read_job(job_id)
    if not job:
        return
    d = JOBS / job_id
    args = ["--audio"] if is_audio(job) else [*(["--lite"] if job.get("lite") else []), *(["--no-stems"] if job.get("no_stems") else [])]
    rc, error, stopped = run_download(job, args, d / "out")
    if stopped:
        return finish_stopped(job)
    text = read_log(job_id)
    info = parse_log(text)
    files = sorted(p.name for p in (d / "out").glob("*.m4a")) if is_audio(job) else output_files(d / "out")
    job["finished"] = now()
    job["name"] = info["name"] or job.get("name")
    if rc == 0 and files:
        # A job fails outright when the audio is missing, so a finished one always has it.
        job.update(status="done", file=files[0], audio=True, files=files)
    else:
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        error = error or skip_reasons(text).get(ONLY_LEVEL)   # why the one download is missing
        job.update(status="failed", error=error or (lines[-1] if lines else f"exit code {rc}"))
    write_job(job)
    (d / STOP).unlink(missing_ok=True)   # asked for too late: the job had already ended


def finish_stopped(job):
    """A stopped job: failed (so Retry and Delete apply, and API clients see an end), with every file it made removed. The record
    and the log stay."""
    d = JOBS / job["id"]
    name = parse_log(read_log(job["id"]))["name"] or job.get("name")
    remove_all_but(d / "out", set())
    (d / "release-lock").unlink(missing_ok=True)
    with open(d / "log.txt", "ab") as log:
        log.write(b"\n--- Stopped ---\n")
    job.update(status="failed", error="Stopped", stopped=True, finished=now(), name=name)
    write_job(job)
    (d / STOP).unlink(missing_ok=True)


def remove_all_but(folder, keep):
    """Delete everything in `folder` except the paths in `keep` and the folders that lead to them."""
    for f in list(folder.iterdir()) if folder.is_dir() else ():
        if f in keep:
            continue
        if f.is_dir() and not f.is_symlink():
            if any(f in k.parents for k in keep):
                remove_all_but(f, keep)
            else:
                shutil.rmtree(f, ignore_errors=True)
        else:
            try:
                _while_busy(lambda: f.unlink(missing_ok=True))
            except OSError:
                pass


def output_files(out_dir):
    """Every output that applies, best first (the first is the main file)."""
    lite = sorted(p.name for p in out_dir.glob("*(lite).mpak"))   # last: it is never the main file of a full job
    packs = [p for p in out_dir.glob("*.mpak") if p.name not in lite]
    markers = [marker for _, _, _, marker in reversed(LEVELS)]
    rank = lambda p: (next((i for i, m in enumerate(markers) if p.name.endswith(m)), len(markers)), p.name)
    return [p.name for p in sorted(packs, key=rank)] + [p.name for p in sorted(out_dir.glob("*_synced.gp"))] + lite


def run_stems(job_id):
    """The detached runner for stems from kept audio: the separation and packing for a done job, from the audio it kept. It takes no
    sync lock (nothing is downloaded). The job is done again whatever happens: its other outputs are still there, and a failed
    separation is a warning in the log, as in the first run."""
    job = read_job(job_id)
    if not job:
        return
    d = JOBS / job_id
    waiting = (d / WAITING).resolve()
    waiting.unlink(missing_ok=True)
    env = {**job_env(), "GPSYNC_WAITING": str(waiting), "GPSYNC_DEADLINE": str(child_deadline())}
    stopped = False
    with open(d / "log.txt", "ab", buffering=0) as log:
        log.write(b"\n--- Making the stems ---\n")
        try:
            run_child([PYTHON, str(Path(__file__).resolve().with_name("mpak_job.py")), "--resume"], d / "out", log, env,
                      MPAK_TIMEOUT, should_stop=lambda: stop_requested(job_id), waiting=waiting)
        except Stopped:
            stopped = True
            log.write(b"WARNING: stems skipped: Stopped\n")
        except subprocess.TimeoutExpired:
            log.write(f"WARNING: stems skipped: Timed out after {MPAK_TIMEOUT}s\n".encode())
    waiting.unlink(missing_ok=True)
    stems.remove_temporary(d / "out" / "work")
    if stopped:   # keep the earlier outputs and what another retry needs; remove what this one made
        remove_all_but(d / "out", kept_for_retry(d / "out", job))
    files = output_files(d / "out")
    job.update(status="done", finished=now(), files=files, file=files[0] if files else job.get("file"), error=None)
    write_job(job)
    (d / STOP).unlink(missing_ok=True)


def adding_level(job):
    """The level a done job is being given, or None."""
    return job["adding"]["level"] if job.get("adding") else None


def start_adding(job, level, version):
    """Start making an output inside a done job, so the song keeps its one listing: Level 1 from the source alone, any other
    by downloading the song again. The caller holds _create_lock."""
    (JOBS / job["id"] / STOP).unlink(missing_ok=True)
    # The job's own times are put back afterwards: they say how long the song took.
    job.update(status="running" if level == 1 else "queued", finished=None,
               adding={"level": level, "started": job.get("started"), "finished": job.get("finished"), "code": version})
    job["started"] = now() if level == 1 else None
    write_job(job)
    spawn_runner("lite" if level == 1 else "add", job["id"])


def end_adding(job, made_lite=False):
    """Make a job that was getting an output done again, with the files it now has."""
    before = job.pop("adding")
    files = output_files(JOBS / job["id"] / "out")
    job.update(status="done", started=before["started"], finished=before["finished"], files=files,
               file=files[0] if files else job.get("file"), error=None)
    if made_lite:
        job["lite_code"] = before["code"]
    if has_output(job, 5):
        job.pop("no_stems", None)
    write_job(job)


def run_add_lite(job_id):
    """The detached runner for a Level 1 pack added to a done job. Like a lite job it downloads nothing from YouTube, so it
    takes no sync lock. The job is done again whatever happens: its other outputs are still there."""
    job = read_job(job_id)
    if not job:
        return
    d = JOBS / job_id
    rc, error = None, None
    with open(d / "log.txt", "ab", buffering=0) as log:
        log.write(b"\n--- Making the Level 1 pack ---\n")
        try:
            rc = run_child([PYTHON, str(Path(__file__).resolve().with_name("mpak_job.py")), "--song", job["song"], "--lite"],
                           d / "out", log, child_env(), MPAK_TIMEOUT, should_stop=lambda: stop_requested(job_id))
        except Stopped:
            error = "Stopped"
        except subprocess.TimeoutExpired:
            error = f"Timed out after {MPAK_TIMEOUT}s"
        if rc != 0:
            lines = [l.strip() for l in read_log(job_id).splitlines() if l.strip()]
            log.write(f"WARNING: could not make the Level 1 pack: {error or lines[-1]}\n".encode())
    shutil.rmtree(d / "out" / "work-lite", ignore_errors=True)
    end_adding(job, rc == 0)
    (d / STOP).unlink(missing_ok=True)


ADD_DIR = "work-add"   # in a job's out/: where the run that adds outputs works, apart from the files already made


def run_add(job_id):
    """The detached runner for Levels 2 to 5 added to a done job: a whole run for the song in a folder of its own, from which
    every output the job lacks is taken. Stems are separated only when Level 5 was asked for. The job is done again
    whatever happens: the files it had are not touched."""
    job = read_job(job_id)
    if not (job and job.get("adding")):
        return
    d = JOBS / job_id
    out, temp, level = d / "out", d / "out" / ADD_DIR, adding_level(job)
    shutil.rmtree(temp, ignore_errors=True)
    temp.mkdir(parents=True)
    start = len(read_log(job_id))
    rc, error, stopped = run_download(job, [] if level == 5 else ["--no-stems"], temp, header=f"Making Level {level}")
    made = set()
    if rc == 0 and not stopped:
        names = output_files(temp)
        for lvl, _, _, marker in LEVELS:
            name = next((n for n in names if n.endswith(marker)), None)
            if name and not has_output(job, lvl):
                os.replace(temp / name, out / name)
                made.add(lvl)
        # The audio this run kept for the stems, for a job that still has none.
        if (temp / "work" / "resume.json").is_file() and not (has_output(job, 5) or 5 in made):
            shutil.rmtree(out / "work", ignore_errors=True)
            os.replace(temp / "work", out / "work")
        elif 5 in made:
            shutil.rmtree(out / "work", ignore_errors=True)
    if level not in made:
        text = read_log(job_id)[start:]
        if stopped:
            why = "Stopped"
        elif rc != 0:
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            why = error or (None if level in skip_reasons(text) else lines[-1] if lines else f"exit code {rc}")
        else:   # the run may have said why itself
            why = None if level in skip_reasons(text) else "the run did not produce it"
        if why:
            with open(d / "log.txt", "ab") as log:
                log.write(f"WARNING: could not make Level {level}: {why}\n".encode())
    shutil.rmtree(temp, ignore_errors=True)
    end_adding(job, 1 in made)
    (d / STOP).unlink(missing_ok=True)


def has_output(job, level):
    marker = next(marker for lvl, _, _, marker in LEVELS if lvl == level)
    return any(n.endswith(marker) for n in job.get("files") or [job.get("file", "")])


def can_make(job, level):
    """A done job that lacks this output and can be given it. A Level 1 download is not added to: its page starts a full
    download instead."""
    if job["status"] != "done" or is_audio(job) or job.get("lite") or job.get("purged") or has_output(job, level):
        return False
    return levels.offers(level) and (level != 5 or stems.available())


def make_output(job_id, level):
    """Start making a missing output of a done job. Returns an error message, or None when it started."""
    if level == 5 and retry_stems(job_id) is None:   # the audio is still kept: nothing to download
        return None
    with _create_lock:   # two clicks start one run
        job = read_job(job_id)
        if not job:
            return "No such job"
        if job["status"] != "done":
            return f"Job is {job['status']}"
        if not can_make(job, level):
            return f"Level {level} cannot be made for this job"
        start_adding(job, level, code_version())
    return None


def kept_for_retry(out, job):
    """The files a done job had before the stems were started: its outputs and the audio and tab in work/."""
    keep = {out / n for n in job.get("files") or [job.get("file")] if n}
    resume = out / "work" / "resume.json"
    try:
        st = json.loads(resume.read_text())
        keep |= {resume, out / "work" / st["gp"], out / "work" / st["mix"]}
    except (OSError, ValueError, KeyError):
        pass
    return keep


def can_retry_stems(job):
    """A done job without stems whose audio is still kept, with stems turned on."""
    if not can_make(job, 5):
        return False
    return (JOBS / job["id"] / "out" / "work" / "resume.json").is_file()


def retry_stems(job_id):
    """Start the stems again for a job. Returns an error message, or None when it started."""
    with _create_lock:   # two clicks start one retry
        job = read_job(job_id)
        if not job:
            return "No such job"
        if not can_retry_stems(job):
            return "Stems cannot be made for this job" if job["status"] == "done" else f"Job is {job['status']}"
        (JOBS / job["id"] / STOP).unlink(missing_ok=True)
        job.pop("no_stems", None)   # stems are wanted after all
        job.update(status="running", started=now(), finished=None)
        write_job(job)
    spawn_runner("stems", job_id)
    return None


# --------------------------------------------------------------------------- #
# Custom stems: a done job's full band pack gives the tab, the audio and the sync that supplied stems are aligned to
# --------------------------------------------------------------------------- #
def full_band_pack(job):
    name = next((n for n in job.get("files") or [] if n.endswith(FULL_BAND)), None)
    path = JOBS / job["id"] / "out" / name if name else None
    return path if path and path.is_file() else None


def can_add_custom(job):
    return (MAX_LEVEL == levels.CUSTOM and job["status"] == "done" and not (is_audio(job) or job.get("lite") or job.get("purged"))
            and full_band_pack(job) is not None)


def no_custom(job):
    """Why a job cannot be given custom stems, or None."""
    if not job:
        return "No such job"
    if MAX_LEVEL < levels.CUSTOM:
        return "Custom stems are not offered by this service"
    if job["status"] != "done":
        return f"Job is {job['status']}"
    if not can_add_custom(job):
        return "This job has no full band pack to align stems to"
    return None


def uploaded(job_id, upload_id):
    """The file sent under an id, or None."""
    folder = JOBS / job_id / UPLOADS / upload_id
    return next((f for f in folder.iterdir() if f.suffix != ".part"), None) if folder.is_dir() else None


def save_upload(job_id, name, body):
    """Keep an audio file for a job's custom stems. Returns (id, file name). Raises RequestError."""
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    stem, _, ext = name.rpartition(".")
    if not stem or ext.lower() not in custom_stems.AUDIO_EXTS:
        raise custom_stems.RequestError("Send an audio file: " + ", ".join(custom_stems.AUDIO_EXTS) + ".")
    if not body or not body.length:
        raise custom_stems.RequestError("The file is empty.")
    root = JOBS / job_id / UPLOADS
    remove_old_uploads(root)
    if root.is_dir() and len(list(root.iterdir())) >= 2 * custom_stems.MAX_STEMS:
        raise custom_stems.RequestError("Too many files are waiting for this job; try again later.")
    upload_id = secrets.token_hex(6)
    folder = root / upload_id
    folder.mkdir(parents=True)
    path = folder / (stem[:100] + "." + ext.lower())
    part = folder / "file.part"
    try:
        with open(part, "wb") as f:
            while chunk := body.read(1 << 20):
                f.write(chunk)
        if body.left:
            raise custom_stems.RequestError("The file did not arrive whole.")
        part.replace(path)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return upload_id, path.name


def remove_old_uploads(root, age=24 * 3600):
    """Files that were sent and never used."""
    for folder in root.iterdir() if root.is_dir() else ():
        try:
            if time.time() - folder.stat().st_mtime > age:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


def add_custom_stems(job_id, text, match_volumes=True):
    """Start making a pack with the stems that `text` lists (custom_stems.parse_request), their volumes set to the balance
    of the song when `match_volumes`. Returns an error message, or None when it started. A pack made this way before is replaced once the new one is ready."""
    try:
        wanted = custom_stems.parse_request(text)
    except custom_stems.RequestError as e:
        return str(e)
    with _create_lock:
        job = read_job(job_id)
        err = no_custom(job)
        if err:
            return err
        d = JOBS / job["id"]
        for stem in wanted:
            if "upload" in stem:
                path = uploaded(job["id"], stem.pop("upload"))
                if not path:
                    return "An uploaded file is no longer there; send it again."
                stem.update(path=str(path.resolve()), name=path.name)
        request = {"pack": str(full_band_pack(job).resolve()), "stems": wanted, "match_volumes": match_volumes}
        (d / CUSTOM_REQUEST).write_text(json.dumps(request), encoding="utf-8")
        (d / STOP).unlink(missing_ok=True)
        job.pop("custom_error", None)
        job.update(status="queued", finished=None,
                   adding={"level": 0, "started": job.get("started"), "finished": job.get("finished"), "code": job.get("code")})
        job["started"] = None
        write_job(job)
    spawn_runner("custom", job["id"])
    return None


ADD_CUSTOM_DIR = "work-custom"   # in a job's out/: where its custom stems run works


def run_custom(job_id):
    """The detached runner for custom stems. The job is done again whatever happens: the files it had are not touched, and
    a failure is kept in `custom_error`."""
    job = read_job(job_id)
    if not (job and job.get("adding")):
        return
    d = JOBS / job_id
    out, temp, request = d / "out", d / "out" / ADD_CUSTOM_DIR, d / CUSTOM_REQUEST
    shutil.rmtree(temp, ignore_errors=True)
    temp.mkdir(parents=True)
    start = len(read_log(job_id))
    rc, error, stopped = run_download(job, ["--custom-stems", str(request.resolve())], temp, header="Adding your stems")
    made = next(iter(temp.glob("*" + CUSTOM)), None) if rc == 0 and not stopped else None
    if made:
        os.replace(made, out / made.name)
    else:
        lines = [l.strip() for l in read_log(job_id)[start:].splitlines() if l.strip()]
        why = "Stopped" if stopped else error or (lines[-1].removeprefix("ERROR: ") if lines else f"exit code {rc}")
        job["custom_error"] = why
        with open(d / "log.txt", "ab") as log:
            log.write(f"WARNING: your stems were not added: {why}\n".encode())
    remove_custom_files(d)
    end_adding(job)
    (d / STOP).unlink(missing_ok=True)


def remove_custom_files(d):
    """What a custom stems run used: its working folder, its request and the files sent for it."""
    shutil.rmtree(d / "out" / ADD_CUSTOM_DIR, ignore_errors=True)
    try:
        wanted = json.loads((d / CUSTOM_REQUEST).read_text(encoding="utf-8"))["stems"]
    except (OSError, ValueError, KeyError):
        wanted = []
    for stem in wanted:
        if "path" in stem and Path(stem["path"]).parent.parent == (d / UPLOADS).resolve():
            shutil.rmtree(Path(stem["path"]).parent, ignore_errors=True)
    (d / CUSTOM_REQUEST).unlink(missing_ok=True)


def recover():
    for j in all_jobs():
        end_interrupted(j, "Interrupted by a service restart")


def end_interrupted(job, why):
    """End what a job's runner, which is gone, left unfinished."""
    (JOBS / job["id"] / WAITING).unlink(missing_ok=True)
    stems.remove_temporary(JOBS / job["id"] / "out" / "work")
    if job.get("adding"):
        shutil.rmtree(JOBS / job["id"] / "out" / ADD_DIR, ignore_errors=True)
        if job["adding"]["level"] == 0:
            remove_custom_files(JOBS / job["id"])
            job["custom_error"] = why
        end_adding(job)
    elif job["status"] in ("queued", "running"):
        job.update(status="failed", error=why, finished=now())
        write_job(job)


def runner_ended(job_id):
    """A job's process is gone (Android). Unless its runner finished, the system ended it, most likely for want of memory. A
    done job that was getting its stems keeps the files it had."""
    job = read_job(job_id)
    if not (job and (job.get("adding") or job["status"] in ("queued", "running"))):
        return
    why = "The job's process ended unexpectedly; the device may have run out of memory"
    kept = job.get("files") and not job.get("adding")
    with open(JOBS / job_id / "log.txt", "ab") as log:
        log.write(f"\nWARNING: {'stems skipped: ' if kept else ''}{why}\n".encode())
    if kept:
        job["status"] = "done"
        job["finished"] = now()
        write_job(job)
    end_interrupted(job, why)
    (JOBS / job_id / STOP).unlink(missing_ok=True)


def sweep():
    """Housekeeping, run at start and every few minutes. Output files (the .gp and .mpak, the bulk of the storage) of a done job are
    deleted FILE_TTL_MINUTES after it finished; the job record and log stay and say `purged`. Whole job folders go after JOB_TTL_MINUTES.
    A purged job is not reused: asking for the song again runs it again. 0 disables either limit."""
    file_ttl = float(os.environ.get("FILE_TTL_MINUTES", "0") or 0) * 60
    job_ttl = float(os.environ.get("JOB_TTL_MINUTES", "0") or 0) * 60
    for j in all_jobs():
        if j["status"] in ("queued", "running"):
            continue
        remove_old_uploads(JOBS / j["id"] / UPLOADS)
        age = seconds_between(j.get("finished") or j["created"])
        if job_ttl and age > job_ttl:
            shutil.rmtree(JOBS / j["id"], ignore_errors=True)
        elif file_ttl and age > file_ttl and not j.get("purged"):   # failed jobs can leave temp files too
            out = JOBS / j["id"] / "out"
            for f in out.iterdir() if out.is_dir() else ():
                f.unlink() if f.is_file() or f.is_symlink() else shutil.rmtree(f, ignore_errors=True)
            if j["status"] == "done":
                j["purged"] = now()
                write_job(j)


# --------------------------------------------------------------------------- #
# API handlers
# --------------------------------------------------------------------------- #
def start_from_params():
    song, matched, err = resolve_song(param("song") or param("q"), param("first") in ("1", "true"))
    if err:
        return None, None, err
    old = read_job(param("retry"))   # set by the Retry button: the failed job this one replaces
    name = old.get("name") if old and old["status"] == "failed" and old["song"] == song else None
    lite = param("output") == "lite" or param("lite") == "1"
    job, created = create_job(song, force=param("force") in ("1", "true"), matched=matched, name=name, lite=lite,
                              no_stems=param("no_stems") == "1")
    return job, created, None


def api_create():
    output = requested_output()
    if not output:
        return api_error(400, OUTPUT_ERROR)
    try:
        job, created, err = start_from_params()
    except NeedsConfirmation as n:
        return emit({"error": "Search text matched these songs; nothing was started. Send the chosen song's ID as song=<id>, "
                              "or repeat the request with first=1 to take the first result.",
                     "query": n.query, "matches": n.matches}, 409, headers=api_headers())
    if err:
        return api_error(400, err)
    emit(view(job, output), 202 if created else 200, headers=api_headers())


def api_audio():
    """A video's link starts the job for its audio. Search text starts nothing unless `first=1` is sent: then the
    best match is started, otherwise the matches are listed for the caller to choose from."""
    if not audio_offered():
        return api_error(404, "This service does not fetch audio.")
    q = param("q")
    if not q:
        return api_error(400, "Provide q=<video link or search text>.")
    video = custom_stems.youtube_id(q)
    if video:
        job, created = create_audio_job(video, force=param("force") in ("1", "true"))
        return emit(view(job), 202 if created else 200, headers=api_headers())
    if re.match(r"(?i)https?://", q):
        return api_error(400, "That is not a YouTube video link.")
    try:
        matches = search_videos(q)
    except RuntimeError as e:
        return api_error(503, f"Search failed: {e}")   # not 502: proxies replace its body with their own page
    if not matches:
        return api_error(400, f"No video matches \"{q}\".")
    if param("first") in ("1", "true"):
        import youtube_audio
        picked = youtube_audio.best_match(matches, q)
        video = custom_stems.youtube_id(picked["url"]) if picked else None
        if video:
            job, created = create_audio_job(video, force=param("force") in ("1", "true"))
            return emit(view(job), 202 if created else 200, headers=api_headers())
    emit({"error": "Search text matched these videos; nothing was started. Send the chosen video's url as q=<url>, "
                   "or repeat the request with first=1 to take the best result.",
          "query": q, "matches": matches}, 409, headers=api_headers())


def api_search():
    q = param("q")
    if not q:
        return api_error(400, "Provide q=<search text>.")
    try:
        size = min(max(int(param("size") or 10), 1), 50)
        emit(search_songs(q, size), headers=api_headers())
    except ValueError:
        api_error(400, "size must be a number.")
    except (urllib.error.URLError, OSError, sources.SourceError) as e:
        api_error(503, search_error(e))   # not 502: proxies replace its body with their own page


def api_list():
    emit([view(j) for j in all_jobs()[:50]], headers=api_headers())


def api_job():
    output = requested_output()
    if not output:
        return api_error(400, OUTPUT_ERROR)
    job = read_job(param("id"))
    if not job:
        return api_error(404, "No such job")
    v = view(job, output)
    if param("log") in ("1", "true"):
        v["log"] = read_log(job["id"])
    emit(v, headers=api_headers())


def api_delete():
    err = delete_job(param("id"))
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    emit({"deleted": param("id")}, headers=api_headers())


def api_stop():
    err = stop_job(param("id"))
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    v = view(read_job(param("id")))
    emit(v, 202 if v["status"] in ("queued", "running") else 200, headers=api_headers())


def api_retry_stems():
    err = retry_stems(param("id"))
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    emit(view(read_job(param("id"))), 202, headers=api_headers())


def api_make():
    value = param("output")
    if value not in OUTPUTS:
        return api_error(400, f"output must be {one_of(list(OUTPUTS))}.")
    err = make_output(param("id"), OUTPUTS[value][0])
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    emit(view(read_job(param("id")), value), 202, headers=api_headers())


def api_stem_upload():
    job = read_job(param("id"))
    err = no_custom(job)
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    try:
        upload_id, name = save_upload(job["id"], param("name"), getattr(_ctx, "upload", None))
    except custom_stems.RequestError as e:
        return api_error(400, str(e))
    emit({"upload": f"upload:{upload_id}", "name": name}, 201, headers=api_headers())


def api_custom_stems():
    try:
        custom_stems.parse_request(param("stems"))
    except custom_stems.RequestError as e:
        return api_error(400, str(e))
    err = add_custom_stems(param("id"), param("stems"), param("match_volumes").lower() not in ("false", "0"))
    if err:
        return api_error(404 if err == "No such job" else 409, err)
    emit(view(read_job(param("id"))), 202, headers=api_headers())


def api_file():
    output = requested_output()
    if not output:
        return api_error(400, OUTPUT_ERROR)
    job = read_job(param("id"))
    if not job:
        return api_error(404, "No such job")
    if job["status"] != "done":
        return api_error(409, f"Job is {job['status']}; no file available")
    if job.get("purged"):
        return api_error(410, "The files of this job were deleted; start the song again")
    names = offered_files(job)
    name = param("name") or next(iter(names), "")
    if output != DEFAULT_OUTPUT and not param("name") and not is_audio(job):
        marker = next(marker for level, _, _, marker in LEVELS if level == OUTPUTS[output][0])
        name = next((n for n in names if n.endswith(marker)), None)
        if not name:
            return api_error(404, f"This job has no {OUTPUTS[output][1]}")
    if name not in names:   # only files the job produced, and no higher than MAX_LEVEL
        return api_error(404, "No such file in this job")
    path = JOBS / job["id"] / "out" / name
    if job["status"] != "done" or not path.is_file():
        return api_error(409, f"Job is {job['status']}; no file available")
    send_file(path)


def send_file(path):
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", path.name)
    emit(path, 200, "audio/mp4" if path.suffix == ".m4a" else "application/octet-stream", api_headers() + [
        f"Content-Disposition: attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(path.name)}"])


def openapi():
    """The API description (app/openapi.json). Open without a token, and it holds no secret and no address."""
    emit((Path(__file__).resolve().parent / "openapi.json").read_bytes(), headers=api_headers())


def opensearch():
    """The OpenSearch description (RFC-less de facto standard: browsers read it to add a search engine). Two result types
    for the same search text: the web page for a person, and the API address that starts a job for a program. Open without
    a token; it names the service's own address and nothing else."""
    esc_attr = lambda s: html.escape(s, quote=True)
    page_url = public_url("/get?q={searchTerms}")
    api_url = public_url("/api/get?q={searchTerms}&first=1")
    audio_url = public_url("/api/audio?q={searchTerms}")
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">\n'
            '  <ShortName>Guitar Pro sync</ShortName>\n'
            '  <Description>Search a tab source and make a synced Guitar Pro file or a Music Pack.</Description>\n'
            '  <InputEncoding>UTF-8</InputEncoding>\n'
            f'  <Url type="text/html" method="get" template="{esc_attr(page_url)}"/>\n'
            f'  <Url type="application/json" method="get" template="{esc_attr(api_url)}"/>\n'
            + (f'  <Url type="audio/mp4" method="get" template="{esc_attr(audio_url)}"/>\n' if audio_offered() else "") +
            '</OpenSearchDescription>\n')
    emit(body, headers=api_headers(), ctype="application/opensearchdescription+xml")


def health():
    if not authorized("health"):  # liveness stays open for the container healthcheck, but says nothing else
        return emit({"ok": True}, headers=api_headers())
    info = {"ok": True, "release": upstream_release(), "stems": levels.makes(levels.AI) and stems.available()}
    if DESKTOP:
        info["active"] = active_work()   # the app asks before it quits to install an update
    emit(info, headers=api_headers())


def active_work():
    """How much quitting now would stop: the queued and running jobs."""
    return sum(j["status"] in ("queued", "running") for j in all_jobs())


# --------------------------------------------------------------------------- #
# Web pages
# --------------------------------------------------------------------------- #
CSS = """
.foot{display:flex;justify-content:center;align-items:center;gap:14px;margin:32px 0 0}
button.linkish{min-height:32px;padding:4px;font-size:.875rem;font-weight:400;color:var(--mute);background:none;border:0;text-decoration:underline;text-underline-offset:2px}
button.linkish:hover{color:var(--fg);background:none}
dialog{width:min(520px,calc(100% - 32px));max-height:calc(100% - 32px);overflow:auto;padding:20px;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:var(--r-lg)}
dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h2{margin:0;font-size:1.125rem;color:var(--fg)}dialog .files{margin:16px 0}dialog form{justify-content:flex-end;margin:0}
button.linkish[hidden],.btn[hidden],progress[hidden]{display:none}
#urls select{flex:1 1 100%}#updates select{flex:1 1 240px}#updates .auto{display:flex;align-items:center;gap:10px}#updates .auto input{flex:none;width:16px;height:16px;min-height:0;margin:0}
.url{display:flex;gap:8px;flex:1 1 100%}.url input{font:.8125rem ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
dialog .file>select{flex:1 1 100%}.url .btn{width:auto}#settings form h2{margin:16px 0 -8px;font-size:.8125rem;color:var(--mute)}.file:has(+#set-custom[hidden]){border-bottom:0}
:root{--bg:#f4f4f4;--surface:#fff;--fg:#2b2b2b;--mute:#5c5c5c;--line:#dcdcdc;--hover:#ebebeb;
--accent:#ad4b14;--accent-hover:#94400f;--on-accent:#fff;--focus:#ad4b14;--link:#ad4b14;
--ok:#2f8a55;--err:#b04a3f;--run:#3b78c4;--wait:#707070;
--r:6px;--r-lg:10px;
--duration-quick:150ms;--duration-fast:250ms;--ease-smooth-out:cubic-bezier(.22,1,.36,1);--scale-small:.98}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0f0f0f;--surface:#2a2a2a;--fg:#d2d2d2;--mute:#999;--line:#363636;
--hover:#2d2d2d;--accent:#bb5a1a;--accent-hover:#cc6a28;--on-accent:#fff;--focus:#e0894f;--link:#e0894f;
--ok:#5fbf85;--err:#e08a80;--run:#7aa7e0;--wait:#8a8a8a}}
:root[data-theme=dark]{--bg:#0f0f0f;--surface:#2a2a2a;--fg:#d2d2d2;--mute:#999;--line:#363636;
--hover:#2d2d2d;--accent:#bb5a1a;--accent-hover:#cc6a28;--on-accent:#fff;--focus:#e0894f;--link:#e0894f;
--ok:#5fbf85;--err:#e08a80;--run:#7aa7e0;--wait:#8a8a8a}
.themebar{display:flex;justify-content:flex-end;margin:-16px 0 8px}
.theme{display:inline-flex;border:1px solid var(--line);border-radius:var(--r);overflow:hidden;background:var(--surface)}
.theme button{display:grid;place-items:center;width:32px;height:28px;padding:0;border:0;background:none;color:var(--mute);cursor:pointer}
.theme button+button{border-left:1px solid var(--line)}
.theme button:hover{background:var(--hover);color:var(--fg)}
.theme button[aria-pressed=true]{background:var(--hover);color:var(--fg)}
.theme svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
main{max-width:680px;margin:0 auto;padding:40px 20px 64px}
h1{font-size:1.6rem;margin:0 0 6px}
h2{font-size:.8125rem;font-weight:600;margin:32px 0 8px;color:var(--mute)}
.loghead{display:flex;align-items:flex-end;justify-content:space-between;gap:8px;margin:32px 0 8px}.loghead h2{margin:0}
button.copy{min-height:32px;padding:4px 12px;font-size:.8125rem;background:var(--surface);color:var(--fg);border-color:var(--line)}
button.copy:hover{background:var(--hover);border-color:var(--mute)}
h3{font-size:1rem;margin:0;font-weight:600}
.sub,.meta{color:var(--mute);font-size:.875rem;font-variant-numeric:tabular-nums}
.sub{margin:0}.meta{margin:2px 0 0;overflow-wrap:anywhere}
a{color:var(--link);text-underline-offset:2px}
.back{margin:0 0 20px;font-size:.875rem}.back a{color:var(--mute)}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
form{display:flex;gap:8px;margin:20px 0}
input,select{flex:1;min-width:0;min-height:44px;padding:10px 12px;font:inherit;color:inherit;background:var(--surface);
border:1px solid var(--line);border-radius:var(--r);transition:border-color var(--duration-quick) var(--ease-smooth-out)}
input:hover{border-color:var(--mute)}input:focus-visible{outline:2px solid var(--focus);outline-offset:-1px;border-color:var(--focus)}
button,.btn{min-height:44px;padding:10px 18px;font:inherit;font-weight:600;line-height:1.2;color:var(--on-accent);
background:var(--accent);border:1px solid var(--accent);border-radius:var(--r);text-decoration:none;cursor:pointer;
display:inline-flex;align-items:center;justify-content:center;white-space:nowrap;
transition:background-color var(--duration-quick) var(--ease-smooth-out),border-color var(--duration-quick) var(--ease-smooth-out),transform var(--duration-quick) var(--ease-smooth-out)}
button:hover,.btn:hover{background:var(--accent-hover);border-color:var(--accent-hover)}
button:active,.btn:active{transform:scale(var(--scale-small))}
.btn.alt{background:var(--surface);color:var(--fg);border-color:var(--line)}
.btn.alt:hover{background:var(--hover);border-color:var(--mute)}
.btn.danger{background:transparent;color:var(--err);border-color:transparent}
.btn.danger:hover{background:var(--hover);border-color:transparent}
button.btn[disabled]{color:var(--mute);background:transparent;border-color:var(--line);cursor:default;transform:none}
.btn.small{min-height:32px;padding:4px 12px;font-size:.8125rem}
.split{display:flex;position:relative}.split>button{flex:1;border-radius:var(--r) 0 0 var(--r)}
.more{display:flex}.more summary{display:grid;place-items:center;min-width:44px;height:100%;color:var(--on-accent);background:var(--accent);border:1px solid var(--accent);border-left-color:var(--on-accent);border-radius:0 var(--r) var(--r) 0;cursor:pointer;list-style:none}
.more summary::-webkit-details-marker{display:none}.more summary:hover{background:var(--accent-hover)}
.btn.alt~.more summary{color:var(--fg);background:var(--surface);border-color:var(--line);border-left:0}.btn.alt~.more summary:hover{background:var(--hover)}
.more summary::before{content:"";width:7px;height:7px;margin-top:-4px;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(45deg)}
.menu{position:absolute;z-index:2;top:calc(100% + 4px);right:0;width:max-content;max-width:min(280px,calc(100vw - 32px));padding:4px;background:var(--surface);border:1px solid var(--line);border-radius:var(--r);box-shadow:0 6px 20px rgba(0,0,0,.18)}
.menu button{display:block;width:100%;text-align:left;white-space:normal;color:var(--fg);background:none;border:0}
.menu button:hover{background:var(--hover)}.menu span{display:block;font-weight:400;font-size:.8125rem;color:var(--mute)}
.group.menus{overflow:visible}.menus li:first-child{border-radius:var(--r-lg) var(--r-lg) 0 0}.menus li:last-child{border-radius:0 0 var(--r-lg) var(--r-lg)}
.toggle{position:absolute;opacity:0;pointer-events:none}.edit{cursor:pointer}
.recent-head{display:flex;justify-content:space-between;align-items:center;margin:32px 0 8px}.recent-head h2{margin:0}
.del{display:none}#edit:checked~.del{display:flex}#edit:checked~ul .del{display:flex}
.edit .off,#edit:checked~.recent-head .on{display:none}#edit:checked~.recent-head .off{display:inline}
#edit:focus-visible~.recent-head .edit{outline:2px solid var(--focus);outline-offset:2px}
.pager{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:12px}
.btn.alt.off{color:var(--mute);background:transparent;border-color:var(--line);cursor:default;transform:none}
.row-end{display:flex;align-items:center;gap:12px;flex-shrink:0;white-space:nowrap}
.group,.files{background:var(--surface);border:1px solid var(--line);border-radius:var(--r-lg);overflow:hidden}
ul{list-style:none;padding:0;margin:0}.group{margin-top:20px}.files{margin-top:0}
li{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);
transition:background-color var(--duration-quick) var(--ease-smooth-out)}
li:last-child{border-bottom:0}li:hover{background:var(--hover)}
li a{color:var(--fg);text-decoration:none;font-weight:500}li a:hover{text-decoration:underline}
li>span:first-child{min-width:0;overflow-wrap:anywhere}
.file{display:flex;justify-content:space-between;align-items:center;gap:8px 16px;flex-wrap:wrap;padding:14px 16px;border-bottom:1px solid var(--line)}
.file:last-child{border-bottom:0}
.file .info{flex:1 1 240px;min-width:0}
.file .kind{font-weight:400;font-size:.875rem;color:var(--mute);margin-left:6px}
.file .btn{min-width:112px}
.file .na{color:var(--mute);font-size:.875rem}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:.875rem;font-weight:600;text-transform:capitalize;color:var(--fg)}
.pill::before{content:"";width:9px;height:9px;border-radius:50%;background:var(--dot)}
.s-done{--dot:var(--ok)}.s-failed{--dot:var(--err)}.s-running{--dot:var(--run)}.s-queued,.s-stopped{--dot:var(--wait)}
.meta-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin:0;color:var(--mute);font-size:.875rem;font-variant-numeric:tabular-nums}
progress{display:block;width:100%;height:6px;margin:16px 0;appearance:none;border:0;border-radius:3px;overflow:hidden;background:var(--line);color:var(--run)}
progress::-webkit-progress-bar{background:var(--line)}progress::-webkit-progress-value{background:var(--run)}progress::-moz-progress-bar{background:var(--run)}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin:20px 0 0}
.actions.end{margin-top:12px}.actions.end .btn.danger{margin-left:-12px}
form.stack{flex-direction:column;align-items:stretch}form.stack input,form.stack textarea,main>form.stack input{flex:none}
form.stack .check{display:flex;align-items:center;gap:10px}form.stack .check input{width:16px;height:16px;min-height:0;margin:0;padding:0}
textarea{padding:10px 12px;font:.875rem/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:inherit;background:var(--surface);border:1px solid var(--line);border-radius:var(--r);resize:vertical}
.warn{color:var(--mute)}.err{color:var(--err);font-weight:500}
pre{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:12px;
overflow:auto;font:.8125rem/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;max-height:340px;white-space:pre-wrap}
@media(max-width:520px){main{padding:24px 16px 48px}main>form{flex-wrap:wrap}main>form input{flex:1 1 100%}main>form button{width:100%}.file .btn{width:100%}.file .na{width:100%}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}button:active,.btn:active{transform:none}}
"""


def esc(s):
    return html.escape(str(s), quote=True)


THEME_HEAD = """<script>try{var t=localStorage.getItem('gpsync-theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t}catch(e){}</script>"""
THEME_JS = """<script>(function(){var g=document.getElementById('theme'),r=document.documentElement;
function cur(){var t=r.dataset.theme;return t==='light'||t==='dark'?t:'auto'}
function show(){[].forEach.call(g.children,function(b){b.setAttribute('aria-pressed',b.dataset.t===cur())})}
g.onclick=function(e){var b=e.target.closest('button');if(!b)return;var n=b.dataset.t;
if(n==='auto')delete r.dataset.theme;else r.dataset.theme=n;
try{n==='auto'?localStorage.removeItem('gpsync-theme'):localStorage.setItem('gpsync-theme',n)}catch(x){}show()};show()})()</script>"""
THEME_BAR = (
    '<div class="themebar"><div class="theme" id="theme" role="group" aria-label="Colour theme">'
    '<button type="button" data-t="light" aria-label="Light" title="Light"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/>'
    '<path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4"/></svg></button>'
    '<button type="button" data-t="auto" aria-label="Match system" title="Match system"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/>'
    '<path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/></svg></button>'
    '<button type="button" data-t="dark" aria-label="Dark" title="Dark"><svg viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z"/></svg></button>'
    '</div></div>')


# The desktop app's web view does not show confirm() dialogs on every system, so a form that asks for confirmation is
# confirmed by pressing its button a second time instead.
DESKTOP_JS = r"""<script>(function(){
document.addEventListener('submit',function(e){var f=e.target;if(!f.dataset.confirm&&!/confirm\(/.test(f.getAttribute('onsubmit')||''))return;
f.dataset.confirm='1';f.removeAttribute('onsubmit');f.onsubmit=null;if(f.dataset.armed)return;e.preventDefault();
var b=f.querySelector('button'),t=b.textContent;f.dataset.armed='1';b.textContent='Press again to confirm';
setTimeout(function(){delete f.dataset.armed;b.textContent=t},4000)},true);})()</script>"""


def download_button(lite=False, alt=False):
    """A search result's submit button with an arrow that offers to skip parts of the download. `lite` makes the main button a
    lite download. The main button comes first, so Enter in the form presses it."""
    cls = ' class="btn alt"' if alt else ""
    flag = ' name="lite" value="1"'
    if ONLY_LEVEL or MAX_LEVEL == levels.LITE:   # one kind of download, so there is nothing to skip
        return f"<button{cls}>Download</button>"
    stems_offered = MAX_LEVEL >= levels.AI
    skip_stems = ('<button name="no_stems" value="1">Skip Stems<span>The Guitar Pro file and Music Packs, without stems.</span></button>'
                  if stems_offered else "")
    return (f'<div class="split"><button{cls}{flag if lite else ""}>{"Level 1 download" if lite else "Download"}</button>'
            '<details class="more"><summary aria-label="More download options" title="More download options"></summary>'
            f'<div class="menu">{skip_stems}'
            f'<button{flag}>{"Skip Audio + Stems" if stems_offered else "Skip Audio"}<span>Tab and YouTube sync only.</span></button></div></details></div>')


# Closes a download menu on Escape or a click elsewhere (it opens and works without this).
MENU_JS = """<script>(function(){function close(keep){[].forEach.call(document.querySelectorAll('details.more[open]'),function(d){if(d!==keep)d.open=false})}
document.addEventListener('click',function(e){close(e.target.closest('details.more'))});
document.addEventListener('keydown',function(e){if(e.key!=='Escape')return;var d=document.querySelector('details.more[open]');
if(d){close();d.querySelector('summary').focus()}})})()</script>"""


def upstream_release():
    marker = UPSTREAM / ".release"
    return marker.read_text().strip() if marker.exists() else None


def integration_url(path):
    """An address for another app to call with its search text in place of `%s`. It carries the access token, if one is set."""
    return public_url(path) + (f"&token={quote(AUTH_TOKEN, safe='')}" if AUTH_TOKEN else "")


def integration_dialog():
    """The footer's "Integrations" modal: the addresses to give to another app."""
    headless = "/api/get?q=%s&first=1"
    entries = [  # (id, name, path, what it does, [(label, path)] to choose the file from)
        ("url-web", "Web UI", "/get?q=%s",
         "Opens this service in the browser. Search text lists the results to pick from; a song ID or URL starts its job. "
         "The finished job has the file to download." if ONLY_LEVEL else
         "The finished job lists each file it made, for you to choose.", None),
        ("url-headless", "Headless, first result", headless,
         "Starts a job for the first search result without asking, and returns the job as JSON. When the job is done, "
         + ("its file_url downloads the file." if ONLY_LEVEL else
            "its file_url downloads the file chosen here. If the job could not make that file, it reports a failure."),
         None if ONLY_LEVEL else
         [("Highest level available", headless)] + [(label, f"{headless}&output={value}") for value, (_, label) in OUTPUTS.items()]),
    ]
    if audio_offered():
        entries.append(("url-audio", "Audio", "/api/audio?q=%s",
                        "A video link starts a job for that video&rsquo;s audio, as an .m4a. Search text returns the matches "
                        "to choose from. MajesticTab finds this address by itself once you add either address above to its "
                        "search providers.", None))
    rows = ""
    for key, name, path, note, choices in entries:
        select = ""
        if choices:
            options = "".join(f'<option value="{esc(integration_url(p))}">{label}</option>' for label, p in choices)
            select = f'<select data-url-for="{key}" aria-label="File to download" autocomplete="off">{options}</select>'
        rows += (f'<div class="file"><div class="info"><h3 id="{key}-name">{name}</h3><p class="meta">{note}</p></div>{select}'
                 f'<div class="url"><input id="{key}" readonly value="{esc(integration_url(path))}" aria-labelledby="{key}-name">'
                 f'<button type="button" class="btn alt" data-copy-from="{key}">Copy</button></div></div>')
    token = " They contain your access token." if AUTH_TOKEN else ""
    return ('<dialog id="urls" aria-labelledby="urls-title"><h2 id="urls-title">Integrations</h2>'
            f'<p class="meta">Replace <code>%s</code> with the search text.{token}</p>'
            f'<div class="files">{rows}</div><form method="dialog"><button class="btn alt small">Close</button></form></dialog>')


def open_source_dialog():
    """The footer's "Open source" modal: what this service is built on."""
    components = [  # (name, version, address, license and role)
        ("Tab Sync Service", None, "https://github.com/cgarst/guitar-tab-sync-service", "This web UI and REST API."),
        ("guitar-pro-youtube-sync", upstream_release() or "unknown", "https://github.com/teaqu/guitar-pro-youtube-sync",
         "MIT. Syncs the tab with YouTube audio."),
        ("Demucs", "htdemucs_6s", "https://github.com/facebookresearch/demucs", "MIT. The model that splits the stems."),
        ("ONNX Runtime", None, "https://github.com/microsoft/onnxruntime", "MIT. Runs the model."),
        ("yt-dlp", None, "https://github.com/yt-dlp/yt-dlp", "Unlicense. Downloads the audio."),
        ("FFmpeg", None, "https://ffmpeg.org", ("LGPL" if DESKTOP or on_android.ENABLED else "GPL") + ". Converts the audio."),
        ("QuickJS", None, "https://bellard.org/quickjs/", "MIT. Runs JavaScript for the downloader.") if on_android.ENABLED
        else ("Deno", None, "https://github.com/denoland/deno", "MIT. Runs JavaScript for the downloader."),
        ("Python", None, "https://www.python.org", "PSF License. Runs the service."),
    ]
    if on_android.ENABLED:
        components.append(("Chaquopy", None, "https://github.com/chaquo/chaquopy", "MIT. Runs Python in the Android app."))
    if DESKTOP:
        components.append(("Tauri", None, "https://github.com/tauri-apps/tauri", "MIT or Apache-2.0. The desktop app shell."))
    rows = "".join(
        f'<div class="file"><div class="info"><h3><a href="{url}" target="_blank" rel="noopener">{name}</a>'
        + (f'<span class="kind">{esc(version)}</span>' if version else "")
        + f'</h3><p class="meta">{note}</p></div></div>' for name, version, url, note in components)
    return ('<dialog id="oss" aria-labelledby="oss-title"><h2 id="oss-title">Open source</h2>'
            f'<div class="files">{rows}</div><form method="dialog"><button class="btn alt small">Close</button></form></dialog>')


# Opens the footer's modals; a click on the backdrop closes one (Escape and the Close button work by themselves). Copy uses
# execCommand where there is no clipboard API (a page served over plain HTTP from another machine).
DIALOG_JS = """<script>(function(){[].forEach.call(document.querySelectorAll('[data-dialog]'),function(b){
var d=document.getElementById(b.dataset.dialog);b.onclick=function(){d.showModal()};
d.addEventListener('click',function(e){if(e.target!==d)return;var r=d.getBoundingClientRect();
if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)d.close()})});
document.addEventListener('change',function(e){var k=e.target.dataset.urlFor;if(k)document.getElementById(k).value=e.target.value});
document.addEventListener('click',function(e){var b=e.target.closest('[data-copy-from]');if(!b)return;
var i=document.getElementById(b.dataset.copyFrom);
function ok(){b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1500)}
function old(){i.select();try{document.execCommand('copy')&&ok()}catch(x){}}
if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(i.value).then(ok,old);else old()})})()</script>"""


def updates_dialog():
    """Desktop and Android apps only: the footer's "Updates" modal. The app does the updating; UPDATES_JS asks it."""
    options = "".join(f'<option value="{value}">{label}</option>' for value, label in (
        ("stable", "Stable"), ("beta", "Beta, and newer stable releases"), ("alpha", "Alpha, and newer beta or stable releases")))
    return ('<dialog id="updates" aria-labelledby="updates-title"><h2 id="updates-title">Updates</h2>'
            '<div class="files"><div class="file"><div class="info"><p id="up-state" role="status"></p>'
            '<p class="meta" id="up-version"></p><p class="meta" id="up-notes" style="white-space:pre-wrap"></p>'
            '<p class="meta err" id="up-error"></p></div><div class="actions" style="margin:0">'
            '<button type="button" class="btn small" id="up-install" hidden></button>'
            '<button type="button" class="btn alt small" id="up-switch" hidden></button>'
            '<button type="button" class="btn alt small" id="up-check">Check now</button></div></div>'
            f'<div class="file"><div class="info"><h3><label for="up-channel">Channel</label></h3></div><select id="up-channel">{options}</select></div>'
            '<div class="file"><label class="auto"><input type="checkbox" id="up-auto"> Check for updates automatically</label></div></div>'
            '<form method="dialog"><button class="btn alt small">Close</button></form></dialog>')


# Shows what the app's updater says (desktop/src-tauri/src/updates.rs, or android_update.py through the Android app's
# TabSyncUpdates). The footer link appears only inside an app, and says when there is an update.
UPDATES_JS = r"""<script>(function(){var t=window.__TAURI__,a=window.TabSyncUpdates;
if(!t&&a)t={core:{invoke:function(n,v){return new Promise(function(ok,no){var r=JSON.parse(a.invoke(n,JSON.stringify(v||{})));
if(r.failure)no(r.failure);else ok(r)})}}};if(!t)return;
function el(i){return document.getElementById(i)}
var link=document.querySelector('[data-dialog=updates]'),box=el('updates'),install=el('up-install'),other=el('up-switch'),
check=el('up-check'),channel=el('up-channel'),auto=el('up-auto'),last=null,timer;
function cap(s){return s.charAt(0).toUpperCase()+s.slice(1)}
function show(s){last=s;link.hidden=false;var idle=s.phase==='idle',u=s.update,w=s.switch_to,text,notes='';
if(s.phase==='checking')text='Checking for updates…';
else if(s.phase==='downloading')text='Downloading'+(s.percent==null?'…':' '+s.percent+'%');
else if(s.phase==='installing')text=a?'Installing…':'Installing. The app restarts when it is done.';
else if(s.note)text=s.note;
else if(u){text='Version '+u.version+' is available.';notes=u.notes;
if(s.busy)text+=' Installing now stops what is still running.'}
else if(w){text='The '+s.channel+' channel has had no new release in a while. '+cap(w.channel)+' version '+w.version+' is available.';notes=w.notes}
else if(!s.checked)text='Not checked yet.';
else if(s.error)text='Could not check for updates.';
else if(!s.latest)text='No release was found on the '+s.channel+' channel.';
else if(s.latest!==s.version)text='You have a newer version than the latest '+s.channel+' release ('+s.latest+'). You will move over when '+s.channel+' passes it.';
else text='You are up to date.';
el('up-state').textContent=text;el('up-version').textContent='Installed: '+s.version;el('up-notes').textContent=notes;
el('up-error').textContent=s.error||'';
install.hidden=!u||!idle;install.textContent=s.busy?'Install anyway':a?'Install':'Install and restart';
other.hidden=!w||!!u||!idle;if(w)other.textContent='Switch to '+cap(w.channel);
check.disabled=channel.disabled=auto.disabled=!idle;
if(document.activeElement!==channel)channel.value=s.channel;auto.checked=s.automatic;
link.textContent=u?'Update available':'Updates'}
function failed(e){el('up-error').textContent=String(e)}
function poll(){clearTimeout(timer);t.core.invoke('update_status').then(show,failed).then(function(){
clearTimeout(timer);timer=setTimeout(poll,box.open||last&&last.phase!=='idle'?500:15000)})}
function call(name,args){t.core.invoke(name,args).then(show,failed).then(poll)}
function save(c){call('update_settings',{channel:c,automatic:auto.checked})}
link.addEventListener('click',poll);
check.onclick=function(){call('update_check')};
install.onclick=function(){call('update_install',{force:!!(last&&last.busy)})};
other.onclick=function(){save(last.switch_to.channel)};
channel.onchange=function(){save(channel.value)};
auto.onchange=function(){save(last.channel)};
poll()})()</script>"""


def settings_dialog():
    """Desktop only: the footer's "Settings" modal. The app keeps the settings; SETTINGS_JS reads and saves them."""
    def row(key, title, note, control):
        return (f'<div class="file"><div class="info"><h3><label for="{key}">{title}</label></h3>'
                f'<p class="meta">{note}</p></div>{control}</div>')

    def keep(key):
        options = "".join(f'<option value="{minutes}">{label}</option>' for minutes, label in (
            (0, "Never"), (1440, "After 1 day"), (10080, "After 7 days"), (43200, "After 30 days")))
        return f'<select id="{key}">{options}</select>'

    def text(key, attrs=""):
        return f'<input id="{key}" autocomplete="off" spellcheck="false" {attrs}>'

    downloads = (
        row("set-folder", "Download folder", "Where the files you download go.",
            f'<div class="url">{text("set-folder")}<button type="button" class="btn alt" id="set-choose">Choose</button></div>')
        + row("set-proxy", "YouTube proxy", "Optional. Sends YouTube downloads through this proxy. It can hold a password.",
              f'<div class="url">{text("set-proxy", "type=password placeholder=http://user:password@host:port")}'
              '<button type="button" class="btn alt" id="set-reveal">Show</button></div>'))
    storage = (
        row("set-files", "Delete a finished job&rsquo;s files",
            "Also applies to older jobs. Files in your download folder stay.", keep("set-files"))
        + row("set-jobs", "Remove finished jobs from the list", "Deletes their files and logs too.", keep("set-jobs")))
    opening = (
        row("set-open", "&ldquo;Open in&rdquo; button", "Shown on a finished job.",
            '<select id="set-open"><option value="majestictab">MajesticTab</option><option value="off">Off</option>'
            '<option value="custom">Another app</option></select>')
        + '<div id="set-custom" hidden>'
        + row("set-label", "App name", "The button reads &ldquo;Open in&rdquo; and this name.", f'<div class="url">{text("set-label")}</div>')
        + row("set-template", "Link", "<code>{url}</code> is the encoded file address, <code>{url_raw}</code> is not.",
              f'<div class="url">{text("set-template", "placeholder=myapp://open?url={url}")}</div>')
        + "</div>")
    separating = row("set-stems", "Separate stems on", "Automatic uses the graphics processor where it can. Choose CPU if that "
                     "fails or is slower on this computer.",
                     '<select id="set-stems"><option value="">Automatic</option><option value="cpu">CPU</option></select>')
    advanced = (
        row("set-port", "Port", "Changing it breaks addresses you copied into other apps.",
            f'<div class="url">{text("set-port", "type=number min=1024 max=65535 required")}</div>')
        + row("set-token", "Access token", "Changing it breaks addresses you copied into other apps. Without one, anything "
              "that can reach the port can use the service.",
              f'<div class="url">{text("set-token", "readonly placeholder=None")}'
              '<button type="button" class="btn alt" id="set-copy" data-copy-from="set-token">Copy</button>'
              '<button type="button" class="btn alt" id="set-generate">Generate new token</button>'
              '<button type="button" class="btn alt" id="set-clear">Clear</button></div>'))
    groups = "".join(f'<div{" hidden" if title == "Stems" and not levels.makes(levels.AI) else ""}><h2>{title}</h2>'
                     f'<div class="files">{rows}</div></div>' for title, rows in (
        ("Downloads", downloads), ("Stems", separating), ("Storage", storage), ("Open in", opening), ("Advanced", advanced)))
    return ('<dialog id="settings" aria-labelledby="settings-title"><h2 id="settings-title">Settings</h2>'
            f'<form id="set-form" novalidate style="display:block;margin:0">{groups}'
            '<p class="meta">Saving a change other than the download folder restarts the app.</p>'
            '<p class="meta err" id="set-error" role="alert"></p>'
            '<div class="actions"><button class="btn small" id="set-save">Save</button>'
            '<button type="button" class="btn alt small" id="set-close">Cancel</button></div></form></dialog>')


# Fills and saves the Settings modal through the app (desktop/src-tauri/src/prefs.rs). The footer link appears only inside
# the app. The values are read again each time it opens, so Cancel drops what was typed.
SETTINGS_JS = r"""<script>(function(){var t=window.__TAURI__;if(!t)return;
function el(i){return document.getElementById('set-'+i)}
var link=document.querySelector('[data-dialog=settings]'),box=document.getElementById('settings'),save=el('save'),
majestic={template:'majestictab://open?url={url}',label:'MajesticTab'},busy=false;
function fail(e){el('error').textContent=String(e);el('save').disabled=false}
function disarm(){busy=false;save.textContent='Save'}
function keep(s,v){if(![].some.call(s.options,function(o){return o.value===String(v)}))s.add(new Option('After '+v+' minutes',v));s.value=v}
function custom(){el('custom').hidden=el('open').value!=='custom'}
function token(v){el('token').value=v;el('copy').disabled=!v;disarm()}
function fill(s){var v=s.values;el('folder').value=v.download_dir;el('folder').placeholder=s.default_download_dir;
el('proxy').value=v.youtube_proxy_url;el('proxy').type='password';el('reveal').textContent='Show';
keep(el('files'),v.file_ttl_minutes);keep(el('jobs'),v.job_ttl_minutes);
el('open').value=!v.open_link_template?'off':v.open_link_template===majestic.template&&v.open_link_label===majestic.label?'majestictab':'custom';
el('template').value=v.open_link_template;el('label').value=v.open_link_label;custom();
el('stems').value=v.stems_device;el('port').value=v.port;token(v.token);el('error').textContent='';save.disabled=false}
function load(){save.disabled=true;return t.core.invoke('prefs_get').then(function(s){link.hidden=false;fill(s)},fail)}
function values(){var open=el('open').value,link=open==='majestictab'?majestic:open==='off'?{template:'',label:''}:
{template:el('template').value,label:el('label').value};
return{download_dir:el('folder').value,youtube_proxy_url:el('proxy').value,file_ttl_minutes:Number(el('files').value),
job_ttl_minutes:Number(el('jobs').value),open_link_template:link.template,open_link_label:link.label,stems_device:el('stems').value,port:Number(el('port').value),
token:el('token').value}}
link.addEventListener('click',load);
el('open').onchange=custom;
el('close').onclick=function(){box.close()};
el('generate').onclick=function(){token([].map.call(crypto.getRandomValues(new Uint8Array(24)),function(b){return(b+256).toString(16).slice(1)}).join(''))};
el('clear').onclick=function(){token('')};
el('reveal').onclick=function(){var p=el('proxy'),hide=p.type==='text';p.type=hide?'password':'text';this.textContent=hide?'Show':'Hide'};
el('choose').onclick=function(){t.core.invoke('prefs_pick_folder').then(function(f){if(f){el('folder').value=f;disarm()}},fail)};
el('form').addEventListener('input',disarm);
el('form').addEventListener('submit',function(e){e.preventDefault();var v=values();el('error').textContent='';
if(!(v.port>=1&&v.port<=65535&&v.port%1===0))return fail('Enter a port from 1024 to 65535.');
if(el('open').value==='custom'&&!v.open_link_template.trim())return fail('Enter the link, or set the button to Off.');
save.disabled=true;t.core.invoke('prefs_save',{values:v,force:busy}).then(function(r){
if(r.busy){busy=true;save.disabled=false;save.textContent='Save and restart anyway';
el('error').textContent='Restarting now stops what is still running.'}
else if(r.restarting)save.textContent='Restarting…';else box.close()},fail)});
load()})()</script>"""


def footer_link(dialog, label):
    return f'<button type="button" class="linkish" data-dialog="{dialog}" aria-haspopup="dialog">{label}</button>'


def page(title, body, refresh=0, status=200, headers=()):
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    updates = DESKTOP or on_android.ENABLED

    def app_link(dialog, label, also=False):   # shown by its script, which only runs inside an app
        return footer_link(dialog, label).replace("<button", "<button hidden", 1) if DESKTOP or also else ""
    emit(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>{meta}
{THEME_HEAD}<style>{CSS}</style></head><body><main>{THEME_BAR}{body}<footer class="foot">{app_link("settings", "Settings")}{footer_link("urls", "Integrations")}{app_link("updates", "Updates", on_android.ENABLED)}{footer_link("oss", "Open source")}</footer>{integration_dialog()}{settings_dialog() if DESKTOP else ""}{updates_dialog() if updates else ""}{open_source_dialog()}</main>{THEME_JS}{DIALOG_JS}{MENU_JS}{DESKTOP_JS + SETTINGS_JS if DESKTOP else ""}{UPDATES_JS if updates else ""}</body></html>""",
         status, "text/html; charset=utf-8", ["Cache-Control: no-store", *headers])


def shown_status(job):
    return "stopped" if job.get("stopped") else job["status"]


def pill(status):
    return f'<span class="pill s-{esc(status)}">{esc(status)}</span>'


# Keeps the front page's Recent list current: jobs also start and change elsewhere (the API, another window). The page
# fetches itself and swaps the parts that differ, leaving the search form alone. The Edit toggle and the keyboard focus stay as
# they are, and nothing changes while a delete waits for its second press. A hidden page waits until it is shown again.
RECENT_JS = """<script>(function(){var timer,busy=false;
function box(){return document.getElementById('recent')}
function sync(a,b){if(a.outerHTML===b.outerHTML)return;var x=a.children,y=b.children,i;
if((a.id==='recent'||a.tagName==='UL')&&x.length===y.length&&[].every.call(x,function(c,i){return c.tagName===y[i].tagName}))
for(i=y.length-1;i>=0;i--)sync(x[i],y[i]);else if(a.id==='recent')a.innerHTML=b.innerHTML;else a.replaceWith(b.cloneNode(true))}
function show(n){var old=box();if(old.querySelector('[data-armed]'))return;
var edit=document.getElementById('edit').checked,f=document.activeElement,had=old.contains(f),href=had&&f.getAttribute('href'),id=had&&f.id;
sync(old,n);document.getElementById('edit').checked=edit;
if(had&&!old.contains(f)){var t=id?document.getElementById(id):href&&old.querySelector('a[href="'+href+'"]');if(t)t.focus({preventScroll:true})}}
function poll(){clearTimeout(timer);if(busy||document.hidden)return;busy=true;
fetch(location.href,{credentials:'same-origin',cache:'no-store',headers:{'X-Poll':'1'}}).then(function(r){return r.ok?r.text():null}).then(function(t){
var n=t&&new DOMParser().parseFromString(t,'text/html').getElementById('recent');if(n)show(n)}).catch(function(){}).then(function(){
busy=false;clearTimeout(timer);timer=setTimeout(poll,2000)})}
document.addEventListener('visibilitychange',poll);
timer=setTimeout(poll,2000)})()</script>"""


PAGE_SIZE = 10   # songs on each page of the front page's Recent list


def title_of(job, v):
    """What a job is called on the pages."""
    return v["name"] or (f"Audio of {job['video']}" if is_audio(job) else "Song " + job["song"])


def page_param():
    """The `page` of the Recent list that was asked for; 1 when there is none."""
    try:
        return max(int(param("page") or 1), 1)
    except ValueError:
        return 1


def front_url(number):
    return f"/?page={number}" if number > 1 else "/"


def pager(number, pages):
    """The links to the newer and older pages, when the list has more than one."""
    if pages < 2:
        return ""

    def link(to, label):
        if 1 <= to <= pages:
            return f'<a class="btn alt small" href="{front_url(to)}">{label}</a>'
        return f'<span class="btn alt small off" aria-disabled="true">{label}</span>'
    return (f'<nav class="pager" aria-label="Pages">{link(number - 1, "&larr; Newer")}'
            f'<span class="meta">Page {number} of {pages}</span>{link(number + 1, "Older &rarr;")}</nav>')


# What the front page says it makes, by MAX_LEVEL.
SUBTITLES = {1: "Tab and YouTube sync.", 2: "Tab and full band audio.", 3: "Tab and full band audio.",
             4: "Tab, full band and backing audio.", 5: "Tab, full band and backing audio, and stems.",
             6: "Tab, full band and backing audio, and stems."}
# And by ONLY_LEVEL, where it differs.
ONLY_SUBTITLES = {5: "Tab and stems.", 6: "Tab and your own stems."}


def index():
    jobs = all_jobs()
    pages = max((len(jobs) + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    number = min(page_param(), pages)   # a page that deletes have emptied shows the last one
    rows = "".join(
        f'<li><span><a href="/job?id={esc(j["id"])}">{esc(title_of(j, view(j)))}</a>'
        f'{" <span class=meta>Level 1</span>" if j.get("lite") and not ONLY_LEVEL else ""}</span>'
        f'<span class="row-end">{pill(shown_status(j))} <span class="meta">{esc(fmt_duration(view(j)["duration_seconds"]))}</span>'
        f'{"" if j["status"] in ("queued", "running") else delete_button(j["id"], hidden=True, from_page=number)}</span></li>'
        for j in jobs[(number - 1) * PAGE_SIZE:number * PAGE_SIZE])
    can_edit = any(j["status"] not in ("queued", "running") for j in jobs)
    delete_all = ('<form class="del" method="post" action="/delete-all" style="margin:0 0 8px" '
                 'onsubmit="return confirm(\'Remove every finished song from the list and delete its files?\')">'
                 '<button class="btn alt small">Delete all</button></form>'
                 if can_edit else "")
    # Delete buttons stay hidden until the Edit toggle (a checkbox, so it needs no script) is on.
    recent = ('<input type="checkbox" id="edit" class="toggle"><div class="recent-head"><h2>Recent</h2>'
              + ('<label for="edit" class="btn alt small edit"><span class="on">Edit</span><span class="off">Done</span></label>'
                 if can_edit else "")
              + "</div>" + delete_all + ('<ul class="group">' + rows + "</ul>" if rows else '<p class="sub">Nothing yet.</p>')
              + pager(number, pages))
    # The form makes everything that applies. Say so when stems are not possible, rather than hiding it.
    stems_note = ("" if not levels.makes(levels.AI) or stems.available() else '<p class="warn">Stems are unavailable: '
                  + ("the stem separator is not installed" if stems.enabled() else "they are turned off") + ".</p>")
    page("Tab Sync Service", f"""
<h1>Tab Sync Service</h1><p class="sub">{ONLY_SUBTITLES.get(ONLY_LEVEL) or SUBTITLES[MAX_LEVEL]}</p>
{stems_note}<form method="post" action="/get" id="search">
<input name="song" placeholder="Song ID, URL or search (artist + title)" required autofocus autocomplete="off">
<button>Download</button></form>
<div id="recent">{recent}</div>{RECENT_JS}""", headers=CORS)   # a browser app reads the Link header here


def results_page(query, lite=False):
    """Search text typed into the form: list what the source found, each with a button that starts the job."""
    try:
        hits = search_songs(query, 10)
    except (urllib.error.URLError, OSError, ValueError, sources.SourceError) as e:
        return page("Tab Sync Service", f'<p class="err">{esc(search_error(e))}</p><p><a href="/">Back</a></p>', status=503)
    rows = "".join(
        f'<li><span>{esc(h["artist"])} &ndash; <a href="{esc(h["url"])}" target="_blank" rel="noopener">{esc(h["title"])}</a> <span class="meta">#{h["song"]}</span></span>'
        f'<form method="post" action="/get" style="margin:0"><input type="hidden" name="song" value="{h["song"]}">'
        f'{download_button(lite, alt=True)}</form></li>' for h in hits)
    body = f'<p class="back"><a href="/">&larr; Back</a></p><h1>Results for &ldquo;{esc(query)}&rdquo;</h1>'
    page("Tab Sync Service", body + (f'<ul class="group menus">{rows}</ul>' if rows else '<p class="sub">Nothing found.</p>'))


def start():
    """The form's POST, or a link (`/get?q=<song id, URL or search text>`). The web page makes everything that applies by default."""
    video = param("audio")   # the Retry button of an audio job
    if video and audio_offered() and ID_RE.match(f"v{video}"):
        job, _ = create_audio_job(video)
        return emit("", 303, "text/plain", [f"Location: /job?id={job['id']}"])
    raw = param("song") or param("q")
    if raw and not normalize_song(raw):
        return results_page(raw, param("lite") == "1" or param("output") == "lite")
    job, _, err = start_from_params()
    if err:
        return page("Tab Sync Service", f'<p class="err">{esc(err)}</p><p><a href="/">Back</a></p>', status=400)
    old = read_job(param("retry"))   # the Retry button: the new job takes the failed one's place
    if old and old["status"] == "failed" and old["id"] != job["id"]:
        delete_job(old["id"])
    emit("", 303, "text/plain", [f"Location: /job?id={job['id']}"])


def make_page():
    """The "Make" button of a missing output: make it on the same job."""
    level = param("level")
    err = make_output(param("id"), int(level)) if level in ("1", "2", "3", "4", "5") else "No such level"
    if err and err != "No such job":
        return page("Tab Sync Service", f'<p class="err">{esc(err)}</p><p><a href="/">Back</a></p>', status=409)
    emit("", 303, "text/plain", [f"Location: /job?id={param('id')}"])


def delete_page():
    """Remove a job from the list and delete its files (the Delete button)."""
    err = delete_job(param("id"))
    if err and err != "No such job":
        return page("Tab Sync Service", f'<p class="err">{esc(err)}</p><p><a href="/">Back</a></p>', status=409)
    emit("", 303, "text/plain", [f"Location: {front_url(page_param())}"])


def stop_page():
    """The Stop button. A job that ended in the meantime just shows its page."""
    stop_job(param("id"))
    emit("", 303, "text/plain", [f"Location: /job?id={param('id')}" if read_job(param("id")) else "Location: /"])


def delete_all_page():
    """Delete every finished or failed job (running and queued ones stay) and delete their files."""
    for j in all_jobs():
        if j["status"] not in ("queued", "running"):
            delete_job(j["id"])
    emit("", 303, "text/plain", ["Location: /"])


def delete_button(job_id, hidden=False, from_page=1):
    """`hidden`: shown only while the list is in edit mode (the Edit toggle). `from_page`: the page of the list to return to."""
    back = f'<input type="hidden" name="page" value="{from_page}">' if from_page > 1 else ""
    return (f'<form{" class=del" if hidden else ""} method="post" action="/delete" style="margin:0" onsubmit="return confirm(&quot;Delete this song and its files?&quot;)"><input type="hidden" name="id" value="{esc(job_id)}">{back}'
            '<button class="btn danger small" title="Remove this song from the list and delete its files">Delete</button></form>')


def stop_button(job):
    retrying = (JOBS / job["id"] / "out" / "work" / "resume.json").is_file() and job.get("files")
    ask = (unnumbered(f"Stop making Level {adding_level(job)}?") if job.get("adding") else
           "Stop making the stems?" if retrying else "Stop this job and delete the files it made?")
    return (f'<form method="post" action="/stop" style="margin:0" onsubmit="return confirm(&quot;{ask}&quot;)">'
            f'<input type="hidden" name="id" value="{esc(job["id"])}"><button class="btn alt small">Stop</button></form>')


def retry_button(job):
    """A failed job's Retry: the form's POST for the same song, which starts a new job (a failed one is never reused) and removes
    this one."""
    field, value = ("audio", job["video"]) if is_audio(job) else ("song", job["song"])
    return (f'<form method="post" action="/get" style="margin:0"><input type="hidden" name="{field}" value="{esc(value)}">'
            f'<input type="hidden" name="retry" value="{esc(job["id"])}">'
            + ('<input type="hidden" name="lite" value="1">' if job.get("lite") else "")
            + ('<input type="hidden" name="no_stems" value="1">' if job.get("no_stems") else "") +
            '<button class="btn small" title="Start this song again as a new job">Retry</button></form>')


def again_button(job, label, title):
    """A button that starts a download of this job's song, as the front page does."""
    return (f'<form method="post" action="/get" style="margin:0"><input type="hidden" name="song" value="{esc(job["song"])}">'
            f'<button class="btn alt" title="{esc(title)}">{esc(label)}</button></form>')


def make_button(job, level):
    title = "Separate the stems and pack them" if level == 5 else unnumbered(f"Make Level {level} and add it to this job")
    label = "Make the file" if ONLY_LEVEL else f"Make Level {level}"
    return (f'<form method="post" action="/make" style="margin:0"><input type="hidden" name="id" value="{esc(job["id"])}">'
            f'<input type="hidden" name="level" value="{level}">'
            f'<button class="btn alt" title="{title}" aria-label="{label}">Make</button></form>')


def file_size(job_id, name):
    """" · 12 MB" for a job's output file, to follow its kind; nothing when the file is not there."""
    try:
        n = (JOBS / job_id / "out" / name).stat().st_size
    except OSError:
        return ""
    for unit in ("KB", "MB", "GB"):
        n /= 1000
        if n < 999.5 or unit == "GB":
            break
    return f" &middot; {n:.1f} {unit}" if n < 9.95 else f" &middot; {n:.0f} {unit}"


def job_page():
    job = read_job(param("id"))
    if not job:
        return page("Not found", '<p class="err">No such job.</p><p><a href="/">Back</a></p>', status=404)
    v = view(job)
    active = v["status"] in ("queued", "running")
    parts = ['<p class="back"><a href="/">&larr; All jobs</a></p>', f'<h1>{esc(title_of(job, v))}</h1>',
             f'<p class="meta-row">{pill(shown_status(v))}']
    if v["status"] == "running":
        parts.append(f'<span>step {v["step"]} of {v["steps"]}</span>')
        pr = v.get("progress")
        if pr:
            parts.append(f'<span>{esc(pr["stage"])}' + (f' {pr["percent"]:g}%' if pr["percent"] is not None else "") + "</span>")
    if v["duration_seconds"] is not None:
        label = "running for" if v["status"] == "running" else "took"
        parts.append(f'<span>{label} {esc(fmt_duration(v["duration_seconds"]))}</span>')
    elif v["status"] == "queued":
        parts.append(f'<span>waiting {esc(fmt_duration(seconds_between(v["created"])))}</span>')
    parts.append("</p>")
    if v.get("source_url"):
        parts.append(f'<p class="meta"><a href="{esc(v["source_url"])}" target="_blank" rel="noopener">{esc(v["source_url"])}</a></p>')
    if active:
        parts.append(f'<progress max="{v["steps"]}" value="{v["step"]}"></progress>')
    if v["status"] == "done" and v.get("purged"):
        parts.append('<p class="warn">The files were deleted to free space. Start the song again to get them.</p>')
    elif v["status"] == "done" and is_audio(job):
        parts.append(f'<h2>Files</h2><div class="files"><div class="file"><div class="info"><h3>M4A<span class="kind">'
                     f'{file_size(job["id"], v.get("file", "")).removeprefix(" &middot; ")}</span></h3>'
                     f'<p class="meta">The video&rsquo;s audio</p></div>'
                     f'<a class="btn" href="{esc(v.get("file_url", ""))}">Download</a></div></div>')
    elif v["status"] == "done":
        # Level 1 to 6. The best file's button is filled (custom stems if there are any), as is Open in when it is set.
        outputs = list(v["outputs"])
        if v.get("open_url"):
            parts.append(f'<div class="actions"><a class="btn" href="{esc(v["open_url"])}">{esc(OPEN_LABEL)}</a></div>')
        custom = v.get("custom_stems")
        primary = None if custom else next((o["level"] for o in reversed(outputs) if o["available"]), None)
        rows = []
        for o in outputs:
            kind = KINDS[o["level"]]
            size = file_size(job["id"], o["name"]) if o["available"] else ""
            subtype = ("" if ONLY_LEVEL else esc(kind)) + (size.removeprefix(" &middot; ") if ONLY_LEVEL else size)
            info = f'<div class="info"><h3>{esc(o["title"])}<span class="kind">{subtype}</span></h3><p class="meta">{esc(o["description"])}</p>'
            if o["available"]:
                cls = "btn" if o["level"] == primary else "btn alt"
                action = f'<a class="{cls}" href="{esc(o["file_url"])}" aria-label="Download {esc(kind)}">Download</a>'
            else:
                # The button says where the file stands; a line of text is added only when there is a cause to tell.
                if o["reason"] not in ("not made", LITE_SKIPPED):
                    reason = unnumbered(o["reason"])
                    info += f'<p class="meta">{esc(reason[:1].upper() + reason[1:])}</p>'
                if v.get("lite"):
                    action = again_button(job, "Download", "Download this song again" if ONLY_LEVEL else
                                          "Start the full download, which makes "
                                          + ("Level 2" if MAX_LEVEL == 2 else f"Levels 2 to {min(MAX_LEVEL, levels.AI)}"))
                elif o["can_make"]:
                    action = make_button(job, o["level"])
                else:
                    action = '<button type="button" class="btn alt" disabled>Not made</button>'
            rows.append(f'<div class="file level-{o["level"]}">{info}</div>{action}</div>')
        if v.get("custom_stems") or v["can_add_custom_stems"]:   # neither when MAX_LEVEL is below 6
            info = (f'<div class="info"><h3>{"MPAK with Custom Stems" if ONLY_LEVEL else "Level 6"}<span class="kind">'
                    + ("" if ONLY_LEVEL else "MPAK with Custom Stems")
                    + (file_size(job["id"], custom["name"]) if custom else "")
                    + '</span></h3><p class="meta">Music Pack with stems you supply, from YouTube or files</p>'
                    + (f'<p class="meta">{esc(v["custom_stems_error"])}</p>' if v.get("custom_stems_error") else "") + "</div>")
            actions = ""
            if v["can_add_custom_stems"]:
                actions = f'<a class="btn alt" href="/custom?id={esc(job["id"])}">{"Replace" if custom else "Add"}</a>'
            if custom:
                actions += f'<a class="btn" href="{esc(custom["file_url"])}" aria-label="Download MPAK with Custom Stems">Download</a>'
            rows.append(f'<div class="file custom">{info}<span class="row-end">{actions}</span></div>')
        parts.append('<h2>Files</h2><div class="files">' + "".join(rows) + "</div>")
    if v.get("stopped"):
        parts.append('<p class="warn">The job was stopped and its files were deleted.</p>')
    elif v["status"] == "failed":
        parts.append(f'<p class="err">{esc(unnumbered(v["error"]))}</p>')
    log = unnumbered(read_log(job["id"]).strip())
    parts.append('<div class="loghead"><h2>Log</h2><button type="button" class="copy" id="copylog">Copy</button></div>')
    parts.append(f'<pre id="log">{esc(log) or "(no output yet)"}</pre>')
    parts.append(f'<p class="meta">Job {esc(v["id"])} &middot; created {esc(v["created"])} &middot; '
                 f'<a href="{esc(v["status_url"])}">JSON</a></p>')
    if active:
        parts.append(f'<div class="actions end">{stop_button(job)}</div>')
    else:
        retry = retry_button(job) if v["status"] == "failed" else ""
        parts.append(f'<div class="actions end">{retry}{delete_button(job["id"])}</div>')
    # While the job runs the page fetches itself and swaps the changed parts in place (no reload, so no flash). The log starts at
    # the newest line and follows new output, unless the reader scrolled up: then it keeps their place.
    body = f'<div id="live" data-active="{1 if active else 0}">{"".join(parts)}</div>'
    body += """<script>(function(){var live=document.getElementById('live');if(!live)return;
var k='gpsync-log-'+location.search,saved=null;try{saved=JSON.parse(sessionStorage.getItem(k))}catch(e){}
function log(){return document.getElementById('log')}
function place(l,s){if(l)l.scrollTop=(s&&!s.bottom)?s.top:l.scrollHeight}
function state(l){return{top:l.scrollTop,bottom:l.scrollTop+l.clientHeight>=l.scrollHeight-4}}
place(log(),saved);
live.addEventListener('click',function(e){var b=e.target.closest('#copylog');if(!b||!log())return;var t=log().textContent;
function ok(){b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1500)}
function old(){var a=document.createElement('textarea');a.value=t;a.style.position='fixed';a.style.opacity='0';document.body.appendChild(a);a.select();
try{document.execCommand('copy')&&ok()}catch(x){}document.body.removeChild(a)}
if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(t).then(ok,old);else old()});
live.addEventListener('scroll',function(e){if(e.target.id==='log')try{sessionStorage.setItem(k,JSON.stringify(state(e.target)))}catch(x){}},true);
function poll(){if(live.dataset.active!=='1')return;
fetch(location.href,{credentials:'same-origin',cache:'no-store'}).then(function(r){return r.ok?r.text():null}).then(function(t){
if(t){var n=new DOMParser().parseFromString(t,'text/html').getElementById('live');
if(n){var l=log(),s=l?state(l):null,done=n.dataset.active!=='1';
var a=live.children,b=n.children;
if(a.length!==b.length){live.innerHTML=n.innerHTML;place(log(),s)}
else for(var i=0;i<b.length;i++)if(a[i].outerHTML!==b[i].outerHTML&&!a[i].querySelector('[data-armed]')){var isLog=a[i].id==='log';a[i].replaceWith(b[i].cloneNode(true));if(isLog)place(log(),s)}
live.dataset.active=n.dataset.active;
if(done)return}}
setTimeout(poll,3000)}).catch(function(){setTimeout(poll,3000)})}
setTimeout(poll,3000)})();</script>"""
    page(title_of(job, v), body)


# Lists the chosen files, each with the instrument its name tells, for the person to set or change. On submit it sends the
# files one at a time, adds the ids they get to the list (with the instrument, when it was set by hand), then submits the
# form. How a name tells an instrument is as in custom_stems.identify.
CUSTOM_JS = r"""<script>(function(){var f=document.getElementById('custom'),files=document.getElementById('files'),
list=f.elements.stems,say=document.getElementById('say'),go=f.querySelector('button'),picks=document.getElementById('picks'),
rules=JSON.parse(f.dataset.rules);
function names(text,pattern){return new RegExp('(?<![a-z])(?:'+pattern+')(?![a-z])').test(text.toLowerCase().replace(/[_.\-]+/g,' '))}
function stemName(file){return file.name.replace(/\.[^.]*$/,'')}
function guess(file){var text=stemName(file);rules.song.forEach(function(w){
text=text.replace(new RegExp(w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'gi'),' ')});
var hits=Object.keys(rules.words).filter(function(k){return names(text,rules.words[k])});return hits.length===1?hits[0]:''}
function show(){picks.textContent='';[].forEach.call(files.files,function(file){
var row=document.createElement('div'),info=document.createElement('div'),h=document.createElement('h3'),s=document.createElement('select');
row.className='file';info.className='info';h.className='meta';h.textContent=file.name;info.appendChild(h);
s.setAttribute('aria-label','Instrument of '+file.name);s.add(new Option('Choose instrument\u2026',''));
Object.keys(rules.labels).forEach(function(k){s.add(new Option(rules.labels[k],k))});s.value=s.dataset.guess=guess(file);
row.appendChild(info);row.appendChild(s);picks.appendChild(row)});picks.hidden=!files.files.length;say.textContent=''}
files.addEventListener('change',show);show();
function line(upload,file,s){if(s.value===s.dataset.guess)return upload;var name=stemName(file).trim();
var keep=s.value==='other'&&name&&name.length<=40&&!/[:=\/]/.test(name)&&!/^(https?|upload)/i.test(name)&&
!Object.keys(rules.words).some(function(k){return names(name,rules.words[k])});
return (keep?name:s.value)+': '+upload}
f.addEventListener('submit',function(e){e.preventDefault();var chosen=[].slice.call(files.files),sent=[],
set=[].slice.call(picks.querySelectorAll('select'));
function fail(m){say.textContent=m;go.disabled=false}
for(var j=0;j<set.length;j++)if(!set[j].value){set[j].focus();return fail('Choose an instrument for '+chosen[j].name+'.')}
go.disabled=true;
function next(i){if(i===chosen.length){var typed=list.value.trim();if(!typed&&!sent.length)return fail('Give at least one address or file.');
list.value=(typed?typed+'\n':'')+sent.join('\n');files.value='';f.submit();return}
var file=chosen[i];say.textContent='Sending '+file.name+' ('+(i+1)+' of '+chosen.length+')\u2026';
fetch('api/job/stem-upload?id='+encodeURIComponent(f.elements.id.value)+'&name='+encodeURIComponent(file.name),
{method:'POST',body:file,credentials:'same-origin',headers:{'Content-Type':'application/octet-stream'}})
.then(function(r){return r.json()}).then(function(r){if(!r.upload)return fail(file.name+': '+r.error);sent.push(line(r.upload,file,set[i]));next(i+1)})
.catch(function(){fail(file.name+' could not be sent.')})}
next(0)})})()</script>"""


def song_words(job):
    """The artist and song title as the job's full band pack has them."""
    try:
        with zipfile.ZipFile(full_band_pack(job)) as z:
            song = json.loads(z.read("manifest.json"))["song"]
        return [w for w in (song.get("title"), song.get("artist")) if w]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile):
        return []


def custom_form(job, text="", error=None, status=200, match_volumes=True):
    v = view(job)
    rules = {"words": custom_stems.WORDS, "labels": custom_stems.LABELS, "song": song_words(job)}
    body = (f'<p class="back"><a href="/job?id={esc(job["id"])}">&larr; Back to the song</a></p>'
            f'<h1>Custom stems</h1><p class="sub">{esc(v["name"] or "Song " + job["song"])}</p>'
            + (f'<p class="err">{esc(error)}</p>' if error else "")
            + f'<form class="stack" id="custom" method="post" action="/custom" data-rules="{esc(json.dumps(rules))}">'
            f'<input type="hidden" name="id" value="{esc(job["id"])}">'
            '<label for="stems">YouTube addresses, one on each line</label>'
            f'<textarea id="stems" name="stems" rows="7" placeholder="https://www.youtube.com/watch?v=&hellip;">{esc(text)}</textarea>'
            '<label for="files">Audio files</label>'
            f'<input type="file" id="files" multiple accept="{",".join("." + e for e in custom_stems.AUDIO_EXTS)}">'
            '<div class="files" id="picks" hidden></div>'
            '<p class="meta">The instrument comes from each video&rsquo;s title or file&rsquo;s name. To set it for a video, '
            'start the line with it, as in <code>guitar: https://youtu.be/&hellip;</code>. For a file, choose it above. '
            'Kick, snare, tom and cymbal stems are mixed into one drum stem. All the stems must start together, as the '
            'parts of one recording do.</p>'
            '<label class="check"><input type="checkbox" name="match_volumes" value="true"'
            f'{" checked" if match_volumes else ""}> Match stem volumes to the song</label>'
            '<button>Add stems</button><p class="meta" id="say" role="status"></p></form>' + CUSTOM_JS)
    page("Custom stems", body, status=status)


def custom_page():
    job = read_job(param("id"))
    err = no_custom(job)
    if err:
        return page("Custom stems", f'<p class="back"><a href="/">&larr; All jobs</a></p><p class="err">{esc(err)}</p>',
                    status=404 if err == "No such job" else 409)
    custom_form(job)


def custom_start_page():
    job = read_job(param("id"))
    if no_custom(job):
        return custom_page()
    match_volumes = param("match_volumes") == "true"   # a box that is not ticked is not sent
    err = add_custom_stems(job["id"], param("stems"), match_volumes)
    if err:
        return custom_form(job, param("stems"), err, 400, match_volumes)
    emit("", 303, "text/plain", [f"Location: /job?id={job['id']}"])


COMMANDS = {
    "custom": custom_page, "custom-start": custom_start_page, "api-stem-upload": api_stem_upload,
    "api-custom-stems": api_custom_stems,
    "index": index, "start": start, "job": job_page, "stop": stop_page, "delete": delete_page, "make": make_page, "delete-all": delete_all_page, "api-delete": api_delete, "api-stop": api_stop, "api-retry-stems": api_retry_stems, "api-make": api_make,
    "api-create": api_create, "api-audio": api_audio, "api-list": api_list, "api-job": api_job, "api-file": api_file, "api-search": api_search,
    "health": health, "openapi": openapi, "opensearch": opensearch,
}
OPEN_COMMANDS = ("health", "openapi", "opensearch")   # need no token (health says less without one)


def dispatch(command, params, headers, upload=None):
    """Run one request: `command` is a key of COMMANDS, `params` the query and form values, `headers` the request headers.
    Returns (status, ["Name: value", ...], body) where body is bytes or a Path."""
    _ctx.params = params
    _ctx.upload = upload
    _ctx.headers = {k.lower(): v for k, v in headers.items()}
    _ctx.set_cookie = []
    _ctx.response = None
    if command in OPEN_COMMANDS or authorized(command):
        # A page opened with a valid ?token= keeps it in a cookie, so later links and forms need no parameter.
        if AUTH_TOKEN and not command.startswith("api-") and param("token") and hmac.compare_digest(
                param("token").encode(), AUTH_TOKEN.encode()):
            _ctx.set_cookie.append(f"Set-Cookie: {COOKIE}={quote(AUTH_TOKEN, safe='')}; Path=/; HttpOnly; SameSite=Lax")
        COMMANDS[command]()
    else:
        deny(command)
    return _ctx.response


if __name__ == "__main__":
    JOBS.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) == 3 and sys.argv[1] in ("run", "stems", "lite", "add", "custom"):
        {"run": run, "stems": run_stems, "lite": run_add_lite, "add": run_add, "custom": run_custom}[sys.argv[1]](sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] in ("recover", "sweep"):
        {"recover": recover, "sweep": sweep}[sys.argv[1]]()
    else:
        sys.exit(f"usage: {sys.argv[0]} recover | sweep | run <job-id> | stems <job-id> | lite <job-id> | add <job-id> | custom <job-id>   (the server is server.py)")
