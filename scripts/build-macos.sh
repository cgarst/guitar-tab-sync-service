#!/bin/sh
# Build the macOS desktop app (.dmg) for this Mac's architecture, install it and start it:
# scripts/build-macos.sh [--version X.Y.Z] [--no-run] [--no-install]
# Installs what is missing with Homebrew: Python 3.12 or newer, Node 22, Rust, and nasm on Intel. Without the Xcode command
# line tools, it opens their installer and stops. For signing and notarization, see desktop/build.py.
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

[ "$INSTALL" = 1 ] || exit 0

set -- src-tauri/target/release/bundle/dmg/*.dmg   # build.py leaves exactly one
mount=$(mktemp -d)
trap 'hdiutil detach "$mount" -quiet 2>/dev/null || true; rmdir "$mount" 2>/dev/null || true' EXIT
hdiutil attach "$1" -mountpoint "$mount" -nobrowse -readonly -quiet
[ -d "$mount/Tab Sync.app" ] || { echo "Tab Sync.app is not in $1" >&2; exit 1; }

running="/Tab Sync.app/Contents/MacOS/"
if pgrep -f "$running" >/dev/null; then
  echo "Closing Tab Sync..."
  osascript -e 'tell application id "net.zathu.tabsync" to quit' >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -f "$running" >/dev/null || break; sleep 1; done
  pkill -f "$running" || true
fi

app="/Applications/Tab Sync.app"
rm -rf "$app"
ditto "$mount/Tab Sync.app" "$app"
if codesign -dv "$app" 2>&1 | grep -q "Signature=adhoc"; then xattr -cr "$app"; fi
echo "Installed $app"
[ "$RUN" = 0 ] || open "$app"
