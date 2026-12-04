#!/bin/sh
# Build the macOS desktop app (.dmg) for this Mac's architecture: scripts/build-macos.sh [--version X.Y.Z]
# Needs Python 3.12 or newer, Node 22 and Rust. For signing and notarization, see desktop/build.py.
set -eu
[ "$(uname -s)" = Darwin ] || { echo "build-macos.sh runs on macOS only" >&2; exit 1; }
cd "$(dirname "$0")/../desktop"

for tool in python3 npm cargo; do
  command -v "$tool" >/dev/null || { echo "$tool was not found" >&2; exit 1; }
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || { echo "Python 3.12 or newer is needed" >&2; exit 1; }

npm ci
python3 fetch_runtime.py
python3 smoke.py
python3 build.py "$@"
python3 smoke.py   # again: signing changes the programs in the runtime
