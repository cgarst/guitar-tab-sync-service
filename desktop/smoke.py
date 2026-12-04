#!/usr/bin/env python3
"""Check an assembled runtime with nothing else on PATH: `python3 desktop/smoke.py [runtime-dir]`.

The bundled ffmpeg, ffprobe and deno run; the bundled Python has the downloader's requirements and can verify HTTPS; the
stem separator makes six stems with a tiny stand-in model (tests/tiny_core.onnx), on the GPU too on a Mac; and the
bundled server makes a job end to end against the fake downloader in tests/ (no network needed for the job).
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "desktop/src-tauri/runtime").resolve()
WINDOWS = os.name == "nt"
PYTHON = RUNTIME / "python" / ("python.exe" if WINDOWS else "bin/python3.12")
BIN = RUNTIME / "bin"

tmp = Path(tempfile.mkdtemp())
env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE")}
env.update(PATH=str(BIN) + (os.pathsep + os.path.join(os.environ["SYSTEMROOT"], "System32") if WINDOWS else ""),
           PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")


def run(*cmd, **kw):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, env=env, timeout=120, **kw)
    if r.returncode:
        sys.exit(f"FAILED: {' '.join(map(str, cmd))}\n{r.stdout}{r.stderr}")
    return r.stdout


exe = ".exe" if WINDOWS else ""
mp3 = tmp / "tone.mp3"
run(BIN / f"ffmpeg{exe}", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "libmp3lame", mp3)
assert "mp3" in run(BIN / f"ffprobe{exe}", "-v", "error", "-show_entries", "stream=codec_name", mp3)
assert run(BIN / f"deno{exe}", "eval", "console.log(6*7)").strip() == "42"
run(PYTHON, "-c", "import yt_dlp, yt_dlp_ejs, requests; requests.get('https://github.com', timeout=30).raise_for_status();"
                  "import urllib.request; urllib.request.urlopen('https://github.com', timeout=30).close()")
assert "--raw" in run(PYTHON, RUNTIME / "upstream" / "sync.py", "--help")
assert (RUNTIME / "upstream" / "assets" / "blank.gp").is_file(), "the downloader's blank tab template is missing"
print("tools and Python are fine")

# The real model is large; this one has its inputs and outputs, and makes six equal parts of the mix.
env["STEMS_MODEL_FILE"] = str(ROOT / "tests" / "tiny_core.onnx")
stems = BIN / f"stems{exe}"
devices = json.loads(run(stems, "probe"))["devices"]
assert devices[-1] == "cpu", devices
# CI's Windows machines have no GPU, so WebGPU is only tried where someone runs this on a computer that has one.
for device in ("cpu", "auto") if sys.platform == "darwin" else ("cpu",):
    out = tmp / f"stems-{device}"
    run(stems, "separate", "--input", mp3, "--out", out, "--format", "mp3", "--models", tmp / "models", "--device", device)
    made = sorted(p.name for p in out.iterdir())
    assert made == sorted(f"{n}.mp3" for n in ("vocals", "drums", "bass", "guitar", "piano", "other")), made
del env["STEMS_MODEL_FILE"]
print(f"the stem separator is fine ({', '.join(devices)})")

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
env.update(DATA_DIR=str(tmp / "data"), UPSTREAM_DIR=str(ROOT / "tests" / "fake_upstream_raw"), UPSTREAM_PYTHON=str(PYTHON),
           HOST="127.0.0.1", PORT=str(port), STEMS_ENABLED="0", GPSYNC_EXIT_ON_STDIN_EOF="1", GPSYNC_DESKTOP="1")
server = subprocess.Popen([str(PYTHON), str(RUNTIME / "app" / "server.py")], stdin=subprocess.PIPE, env=env)


def get(path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
        return json.load(r)


try:
    job = None
    for _ in range(300):
        try:
            job = get(f"/api/job?id={job['id']}") if job else get("/api/get?q=23063")
        except OSError:
            if server.poll() is not None:
                sys.exit("FAILED: the server exited")
        if job and job["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    if not job or job["status"] != "done":
        sys.exit(f"FAILED: {json.dumps(job and get('/api/job?log=1&id=' + job['id']), indent=2)}")
    print("job done:", ", ".join(f["name"] for f in job["files"]))
    server.stdin.close()
    server.wait(timeout=30)
finally:
    if server.poll() is None:
        server.kill()
