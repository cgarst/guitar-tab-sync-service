#!/bin/sh
# Build the Windows desktop app (NSIS installer), install it and start it:
# scripts/build-windows.sh [--version X.Y.Z] [--no-run] [--no-install]
# Run it on x64 Windows in Git Bash. Installs what is missing with winget: Python 3.12 or newer, Node 22, Rust (MSVC
# toolchain) and the Visual Studio C++ build tools. Windows may ask for permission.
# Installing closes a running Tab Sync, which stops its jobs. --no-run does not start it; --no-install only builds.
set -eu
RUN=1
INSTALL=1
n=$#
while [ "$n" -gt 0 ]; do   # take out our options; the rest go to desktop/build.py
  arg=$1; shift; n=$((n - 1))
  case $arg in
    --no-run) RUN=0 ;;
    --no-install) INSTALL=0 ;;
    *) set -- "$@" "$arg" ;;
  esac
done
case "$(uname -s)" in
  MINGW*|MSYS*) ;;
  *) echo "build-windows.sh runs on Windows only, in Git Bash" >&2; exit 1 ;;
esac
cd "$(dirname "$0")/../desktop"
export PYTHONUTF8=1

winget_install() {
  command -v winget >/dev/null || { echo "$1 is missing, and winget (App Installer) is needed to install it" >&2; exit 1; }
  id=$1; shift
  echo "installing $id"
  # winget also fails when there is nothing to do; the checks after each install decide.
  winget install --exact --id "$id" --source winget --accept-package-agreements --accept-source-agreements "$@" || true
}
still_missing() { echo "$1 is still not usable. If it was just installed, open a new Git Bash and run this script again." >&2; exit 1; }

# An installer changes PATH for new shells only, so also look where each one puts its programs.
LOCAL=$(cygpath -u "$LOCALAPPDATA")
PROGRAMS=$(cygpath -u "$PROGRAMFILES")
CARGO_BIN=$(cygpath -u "$USERPROFILE")/.cargo/bin

# python.org installs "python"; "python3" is often only the Microsoft Store stub.
find_python() {
  for p in python python3 "$LOCAL/Programs/Python/Python312/python.exe" "$PROGRAMS/Python312/python.exe"; do
    if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then PYTHON=$p; return 0; fi
  done
  return 1
}
node_ok() { command -v npm >/dev/null && node -e 'process.exit(parseInt(process.versions.node) < 22 ? 1 : 0)' >/dev/null 2>&1; }
msvc_ok() {
  vswhere="$(cygpath -u "$(printenv 'ProgramFiles(x86)')")/Microsoft Visual Studio/Installer/vswhere.exe"
  [ -x "$vswhere" ] &&
    [ -n "$("$vswhere" -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath)" ]
}

if ! find_python; then
  winget_install Python.Python.3.12
  find_python || still_missing "Python 3.12"
fi
if ! node_ok; then
  winget_install OpenJS.NodeJS.22
  PATH="$PROGRAMS/nodejs:$PATH"
  node_ok || still_missing "Node 22"
fi
if ! msvc_ok; then
  winget_install Microsoft.VisualStudio.2022.BuildTools \
    --override "--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
  msvc_ok || { echo "The C++ build tools are still missing: add \"Desktop development with C++\" in the Visual Studio Installer" >&2; exit 1; }
fi
command -v cargo >/dev/null || PATH="$PATH:$CARGO_BIN"
if ! command -v cargo >/dev/null; then
  winget_install Rustlang.Rustup
  command -v rustup >/dev/null || still_missing Rust
  rustup default stable-msvc
  command -v cargo >/dev/null || still_missing Rust
fi

npm ci
"$PYTHON" fetch_runtime.py
"$PYTHON" smoke.py
"$PYTHON" build.py "$@"

[ "$INSTALL" = 1 ] || exit 0

set -- src-tauri/target/release/bundle/nsis/*.exe   # build.py leaves exactly one
if tasklist //FI "IMAGENAME eq tab-sync.exe" | grep -qi tab-sync.exe; then
  echo "Closing Tab Sync..."
  taskkill //IM tab-sync.exe >/dev/null 2>&1 || true
  sleep 5
  taskkill //F //T //IM tab-sync.exe >/dev/null 2>&1 || true
fi
echo "Installing Tab Sync..."
"$1" //S   # silent, for the current user; Git Bash turns //S into /S
app="$LOCAL/Tab Sync/tab-sync.exe"
[ -x "$app" ] || { echo "Installed, but $app was not found, so it was not started" >&2; exit 1; }
echo "Installed $app"
if [ "$RUN" = 1 ]; then "$app" >/dev/null 2>&1 & fi
