#!/bin/sh
# Build static LGPL ffmpeg and ffprobe with libmp3lame for this Mac's architecture: build_ffmpeg_macos.sh <out-dir>
# Only system libraries are linked, so the two programs run on a machine without Homebrew.
set -eu
OUT=$1
FFMPEG=8.1.4
FFMPEG_SHA=8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac
LAME=3.100
LAME_SHA=ddfe36cab873794038ae2c1210557ad34857a4b6bdc515785d1da9e175b1da1e
export MACOSX_DEPLOYMENT_TARGET=11.0
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"
JOBS=$(sysctl -n hw.ncpu)

curl -fsSL -o lame.tar.gz "https://downloads.sourceforge.net/project/lame/lame/$LAME/lame-$LAME.tar.gz"
echo "$LAME_SHA  lame.tar.gz" | shasum -a 256 -c -
curl -fsSL -o ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-$FFMPEG.tar.xz"
echo "$FFMPEG_SHA  ffmpeg.tar.xz" | shasum -a 256 -c -
tar xf lame.tar.gz
tar xf ffmpeg.tar.xz

ARCH=$(uname -m)
[ "$ARCH" = arm64 ] && LAME_ARCH=aarch64 || LAME_ARCH=x86_64
( cd "lame-$LAME"
  ./configure --build="$LAME_ARCH-apple-darwin" --prefix="$WORK/deps" --disable-shared --enable-static --disable-frontend >/dev/null
  make -j"$JOBS" >/dev/null && make install >/dev/null )

( cd "ffmpeg-$FFMPEG"
  # nasm is only needed for the x86 assembly.
  ASM=; [ "$ARCH" = x86_64 ] && ! command -v nasm >/dev/null && ASM=--disable-x86asm
  ./configure --disable-autodetect --enable-securetransport --enable-zlib --enable-libmp3lame \
    --disable-doc --disable-ffplay --disable-debug --enable-static --disable-shared \
    --extra-cflags="-I$WORK/deps/include" --extra-ldflags="-L$WORK/deps/lib" $ASM >/dev/null
  make -j"$JOBS" >/dev/null )

mkdir -p "$OUT"
cp "ffmpeg-$FFMPEG/ffmpeg" "ffmpeg-$FFMPEG/ffprobe" "$OUT/"
cp "ffmpeg-$FFMPEG/COPYING.LGPLv2.1" "$OUT/ffmpeg.txt"
cp "lame-$LAME/COPYING" "$OUT/lame.txt"
cat > "$OUT/ffmpeg-source.txt" <<TXT
ffmpeg and ffprobe were built by desktop/build_ffmpeg_macos.sh (LGPL configuration) from
https://ffmpeg.org/releases/ffmpeg-$FFMPEG.tar.xz and
https://downloads.sourceforge.net/project/lame/lame/$LAME/lame-$LAME.tar.gz
TXT
