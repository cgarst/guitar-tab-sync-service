#!/bin/sh
# Build the macOS desktop app (.dmg) for this Mac's architecture: scripts/build-macos.sh [--version X.Y.Z]
# Installs what is missing with Homebrew: Python 3.12 or newer, Node 22, Rust, and nasm on Intel. Without the Xcode command
# line tools, it opens their installer and stops. For signing and notarization, see desktop/build.py.
set -eu
[ "$(uname -s)" = Darwin ] || { echo "build-macos.sh runs on macOS only" >&2; exit 1; }
cd "$(dirname "$0")/../desktop"

brew_install() {
  command -v brew >/dev/null || { echo "$1 is missing, and Homebrew is needed to install it: https://brew.sh" >&2; exit 1; }
  # "brew install" fails or upgrades when the formula is already there.
  brew list --versions "$1" >/dev/null 2>&1 || { echo "installing $1"; brew install "$1"; }
}
python_ok() { python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; }
node_ok() { command -v npm >/dev/null && node -e 'process.exit(parseInt(process.versions.node) < 22 ? 1 : 0)' >/dev/null 2>&1; }

if ! xcode-select -p >/dev/null 2>&1; then
  xcode-select --install || true
  echo "Finish installing the Xcode command line tools, then run this script again." >&2
  exit 1
fi
if ! python_ok; then
  brew_install python@3.12
  PATH="$(brew --prefix python@3.12)/libexec/bin:$PATH"
  python_ok || { echo "Python 3.12 or newer is still not usable" >&2; exit 1; }
fi
if ! node_ok; then
  brew_install node@22   # not linked into Homebrew's bin; used for this build only
  PATH="$(brew --prefix node@22)/bin:$PATH"
  node_ok || { echo "Node 22 or newer is still not usable" >&2; exit 1; }
fi
command -v cargo >/dev/null || PATH="$PATH:$HOME/.cargo/bin"   # rustup, in a shell that has not loaded it
if ! command -v cargo >/dev/null; then
  brew_install rust
  command -v cargo >/dev/null || { echo "cargo is still not usable" >&2; exit 1; }
fi
# ffmpeg builds without nasm on Intel, but without its x86 assembly.
if [ "$(uname -m)" = x86_64 ] && ! command -v nasm >/dev/null; then brew_install nasm; fi

npm ci
python3 fetch_runtime.py
python3 smoke.py
python3 build.py "$@"
python3 smoke.py   # again: signing changes the programs in the runtime
