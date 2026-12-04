#!/usr/bin/env python3
"""Stand-in for the `stems` program (separator/) in offline tests, set through STEMS_BIN. Writes six small stem files.

The first separation of song 888 fails, and the one after it works (a retry, from the same work folder).
    FAKE_STEMS_PROBE=fail            `probe` fails, as a program that cannot start would
    FAKE_STEMS_DEVICES=coreml,cpu    what `probe` reports (default cpu)
    FAKE_STEMS_GPU=fail|crash        what happens when separating with --device auto
    FAKE_STEMS_SECONDS=2             how long a separation takes
    FAKE_STEMS_EVENTS=<file>         a line is added when a separation starts and when it ends
"""
import json
import os
import sys
import time
from pathlib import Path

NAMES = ("vocals", "drums", "bass", "guitar", "piano", "other")


def event(text):
    if os.environ.get("FAKE_STEMS_EVENTS"):
        with open(os.environ["FAKE_STEMS_EVENTS"], "a") as f:
            f.write(f"{text} {time.time()}\n")


def main(argv):
    if argv == ["probe"]:
        if os.environ.get("FAKE_STEMS_PROBE") == "fail":
            sys.exit("cannot start")
        print(json.dumps({"version": "0.0-fake", "devices": os.environ.get("FAKE_STEMS_DEVICES", "cpu").split(",")}))
        return 0
    assert argv[0] == "separate", argv
    options = dict(zip(argv[1::2], argv[2::2]))
    mix, out = Path(options["--input"]), Path(options["--out"])
    assert mix.is_file() and Path(options["--models"]).is_absolute(), options
    out.mkdir(parents=True, exist_ok=True)
    (out / ".stems-tmp").mkdir(exist_ok=True)
    (out / ".stems-tmp" / "mix.f32").write_bytes(b"x" * 100)
    event("start")
    print(f"Separating on {options['--device']}", flush=True)
    gpu = os.environ.get("FAKE_STEMS_GPU")
    if gpu and options["--device"] == "auto":
        if gpu == "crash":
            sys.stdout.flush()
            os.abort()
        print("the separation model could not run: no usable adapter", flush=True)
        return 3
    if "Song 888" in mix.name and not (out / "failed-once").exists():
        (out / "failed-once").touch()
        print("the separation model could not run: separation blew up (out of memory)", flush=True)
        return 1
    print("Separating 50%", flush=True)
    time.sleep(float(os.environ.get("FAKE_STEMS_SECONDS", "0.2")))
    for name in NAMES:
        (out / f"{name}.{options['--format']}").write_bytes(f"ID3fake-{name}".encode())
    (out / ".stems-tmp" / "mix.f32").unlink()
    (out / ".stems-tmp").rmdir()
    print("Separating 100%", flush=True)
    event("end")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
