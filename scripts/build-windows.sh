#!/bin/sh
# Build the Windows desktop app (NSIS installer): scripts/build-windows.sh [--version X.Y.Z]
# Run it on x64 Windows in Git Bash. Installs what is missing with winget: Python 3.12 or newer, Node 22, Rust (MSVC
# toolchain) and the Visual Studio C++ build tools. Windows may ask for permission.
set -eu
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
