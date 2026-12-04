#!/bin/sh
# Build the native pieces for Android arm64 into ../app/src/main/jniLibs/arm64-v8a/ (16 KB page aligned):
#   libffmpeg.so libffprobe.so  programs (LGPL, with libmp3lame), named as libraries so Android unpacks them
#   libqjs.so                   QuickJS, which yt-dlp needs
#   libseparator.so             separator/ as a C library, with the NDK's libc++_shared.so
# build.sh [ffmpeg|qjs|separator ...]   Their license texts go to work/licenses/.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
SDK=${ANDROID_HOME:-$HOME/Library/Android/sdk}
# The pinned NDK, whatever ANDROID_NDK_HOME says; TABSYNC_NDK names another place for it.
NDK=${TABSYNC_NDK:-$SDK/ndk/27.2.12479018}
case $(uname -s) in Darwin) HOST=darwin-x86_64 ;; *) HOST=linux-x86_64 ;; esac
TOOLS=$NDK/toolchains/llvm/prebuilt/$HOST
API=29
CC=$TOOLS/bin/aarch64-linux-android$API-clang
AR=$TOOLS/bin/llvm-ar
RANLIB=$TOOLS/bin/llvm-ranlib
STRIP=$TOOLS/bin/llvm-strip
ALIGN="-Wl,-z,max-page-size=16384"
OUT=$HERE/../app/src/main/jniLibs/arm64-v8a
WORK=$HERE/work
LICENSES=$WORK/licenses
JOBS=$(getconf _NPROCESSORS_ONLN)
FFMPEG=8.1.4
FFMPEG_SHA=8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac
LAME=3.100
LAME_SHA=ddfe36cab873794038ae2c1210557ad34857a4b6bdc515785d1da9e175b1da1e
QUICKJS=2026-06-04
QUICKJS_SHA=b376e839b322978313d929fd20663b11ba58b75df5a46c126dd19ea2fa70ad2a
FFMPEG_URL=https://ffmpeg.org/releases/ffmpeg-$FFMPEG.tar.xz
LAME_URL=https://downloads.sourceforge.net/project/lame/lame/$LAME/lame-$LAME.tar.gz
QUICKJS_URL=https://bellard.org/quickjs/quickjs-$QUICKJS.tar.xz
mkdir -p "$OUT" "$LICENSES" "$HERE/dl"

unpack() {   # url sha256 folder
  folder=${3:?no folder to unpack}
  file=$HERE/dl/${1##*/}
  [ -f "$file" ] || { curl -fsSL -o "$file.part" "$1" && mv "$file.part" "$file"; }
  echo "$2  $file" | shasum -a 256 -c -
  rm -rf "${WORK:?}/${folder:?}"
  tar xf "$file" -C "$WORK"
}

build_ffmpeg() {
  unpack "$LAME_URL" $LAME_SHA lame-$LAME
  unpack "$FFMPEG_URL" $FFMPEG_SHA ffmpeg-$FFMPEG
  ( cd "$WORK/lame-$LAME"
    ./configure --host=aarch64-linux-android --prefix="$WORK/deps" --disable-shared --enable-static --disable-frontend \
      CC="$CC" AR="$AR" RANLIB="$RANLIB" CFLAGS="-O2 -fPIC" >/dev/null
    make -j"$JOBS" >/dev/null && make install >/dev/null )
  ( cd "$WORK/ffmpeg-$FFMPEG"
    ./configure --target-os=android --arch=aarch64 --enable-cross-compile --cc="$CC" --ar="$AR" --ranlib="$RANLIB" \
      --nm="$TOOLS/bin/llvm-nm" --strip="$STRIP" --disable-autodetect --enable-zlib --enable-libmp3lame --disable-doc \
      --disable-ffplay --disable-debug --disable-indevs --disable-outdevs --enable-static --disable-shared \
      --extra-cflags="-I$WORK/deps/include" --extra-ldflags="-L$WORK/deps/lib $ALIGN" >/dev/null
    make -j"$JOBS" >/dev/null )
  cp "$WORK/ffmpeg-$FFMPEG/ffmpeg" "$OUT/libffmpeg.so"
  cp "$WORK/ffmpeg-$FFMPEG/ffprobe" "$OUT/libffprobe.so"
  "$STRIP" "$OUT/libffmpeg.so" "$OUT/libffprobe.so"
  cp "$WORK/ffmpeg-$FFMPEG/COPYING.LGPLv2.1" "$LICENSES/ffmpeg.txt"
  cp "$WORK/lame-$LAME/COPYING" "$LICENSES/lame.txt"
  printf 'ffmpeg and ffprobe were built by android/native/build.sh (LGPL configuration) from\n%s and\n%s\n' \
    "$FFMPEG_URL" "$LAME_URL" > "$LICENSES/ffmpeg-source.txt"
}

build_qjs() {
  unpack "$QUICKJS_URL" $QUICKJS_SHA quickjs-$QUICKJS
  ( cd "$WORK/quickjs-$QUICKJS"
    # The REPL is compiled to C by qjsc, which has to run here: build that for this computer first.
    make -j"$JOBS" qjsc >/dev/null 2>&1
    make repl.c >/dev/null
    "$CC" -O2 -flto -fwrapv -D_GNU_SOURCE -DCONFIG_VERSION="\"$(cat VERSION)\"" $ALIGN -o "$OUT/libqjs.so" \
      qjs.c repl.c quickjs.c quickjs-libc.c cutils.c libregexp.c libunicode.c dtoa.c -lm -ldl
    "$STRIP" "$OUT/libqjs.so" )
  cp "$WORK/quickjs-$QUICKJS/LICENSE" "$LICENSES/quickjs.txt"
}

build_separator() {
  ( cd "$REPO/separator"
    CARGO_TARGET_AARCH64_LINUX_ANDROID_LINKER="$CC" CC_aarch64_linux_android="$CC" AR_aarch64_linux_android="$AR" \
    CARGO_TARGET_AARCH64_LINUX_ANDROID_RUSTFLAGS="-C link-arg=$ALIGN" \
      cargo rustc --release --locked --lib --crate-type cdylib --target aarch64-linux-android )
  cp "$REPO/separator/target/aarch64-linux-android/release/libseparator.so" "$OUT/"
  cp "$TOOLS/sysroot/usr/lib/aarch64-linux-android/libc++_shared.so" "$OUT/"
  "$STRIP" "$OUT/libc++_shared.so"
}

for what in ${@:-ffmpeg qjs separator}; do build_$what; done
for f in "$OUT"/*.so; do
  align=$("$TOOLS/bin/llvm-readelf" -lW "$f" | awk '$1=="LOAD"{print $NF}' | sort -u | tr '\n' ' ')
  echo "$(basename "$f") $(wc -c < "$f" | tr -d ' ') bytes, load alignment $align"
  [ "$align" = "0x4000 " ] || { echo "$f is not aligned for 16 KB pages" >&2; exit 1; }
done
