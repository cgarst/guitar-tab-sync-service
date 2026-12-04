#!/bin/sh
# Build the Windows desktop app (NSIS installer): scripts/build-windows.sh [--version X.Y.Z]
# Run it on x64 Windows in Git Bash. Needs Python 3.12 or newer, Node 22 and Rust (MSVC toolchain).
set -eu
case "$(uname -s)" in
  MINGW*|MSYS*) ;;
  *) echo "build-windows.sh runs on Windows only, in Git Bash" >&2; exit 1 ;;
esac
cd "$(dirname "$0")/../desktop"
export PYTHONUTF8=1

# python.org installs "python"; "python3" is often only the Microsoft Store stub.
PYTHON=
for p in python python3; do
  if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then PYTHON=$p; break; fi
done
[ -n "$PYTHON" ] || { echo "Python 3.12 or newer was not found" >&2; exit 1; }
for tool in npm cargo; do
  command -v "$tool" >/dev/null || { echo "$tool was not found" >&2; exit 1; }
done

npm ci
"$PYTHON" fetch_runtime.py
"$PYTHON" smoke.py
"$PYTHON" build.py "$@"
