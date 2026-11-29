#!/bin/sh
# Builds the pinned versions of nqptp and shairport-sync into .deps/.
# With FFMPEG=minimal, also a small FFmpeg of its own, for the release archives (tools/dist).
set -eu

SHAIRPORT_VERSION=5.6.2
NQPTP_VERSION=1.2.9
FFMPEG_VERSION=n7.1.1

ROOT=$(cd "$(dirname "$0")" && pwd)
DEPS=${DEPS:-$ROOT/.deps}
FFMPEG=${FFMPEG:-system}
mkdir -p "$DEPS/bin"

SUDO=sudo
[ "$(id -u)" = 0 ] && SUDO=

case "$(uname -s)" in
Darwin)
  if [ "$FFMPEG" = minimal ]; then AUDIO="lame dylibbundler"; else AUDIO=ffmpeg; fi
  # shellcheck disable=SC2086  # AUDIO holds several packages
  brew install autoconf automake libtool pkgconf $AUDIO libconfig libplist libsodium libgcrypt libsoxr popt openssl@3
  export CC=/usr/bin/clang CXX=/usr/bin/clang++
  export PKG_CONFIG_PATH="$(brew --prefix openssl@3)/lib/pkgconfig:$(brew --prefix)/lib/pkgconfig"
  export CFLAGS="-I$(brew --prefix)/include -O2" CXXFLAGS="-I$(brew --prefix)/include -O2" LDFLAGS="-L$(brew --prefix)/lib"
  MDNS="--with-os=darwin --with-dns_sd"
  ;;
Linux)
  # Debian and Ubuntu. Elsewhere, install the same libraries with your package manager.
  if command -v apt-get >/dev/null; then
    if [ "$FFMPEG" = minimal ]; then AUDIO="nasm libmp3lame-dev patchelf"
    else AUDIO="ffmpeg libavutil-dev libavcodec-dev libavformat-dev"; fi
    $SUDO apt-get update -qq
    # shellcheck disable=SC2086  # AUDIO holds several packages
    $SUDO apt-get install -y --no-install-recommends build-essential ca-certificates git autoconf automake libtool \
      pkg-config python3 avahi-daemon libavahi-client-dev libpopt-dev libconfig-dev libssl-dev libsoxr-dev \
      libplist-dev libplist-utils libsodium-dev uuid-dev libgcrypt-dev xxd $AUDIO
  fi
  MDNS="--with-avahi"
  ;;
*)
  echo "Unsupported system: $(uname -s)" >&2
  exit 1
  ;;
esac

fetch() { # owner, repository, version
  rm -rf "$DEPS/src/$2"
  git clone --quiet --depth 1 --branch "$3" "https://github.com/$1/$2.git" "$DEPS/src/$2"
}

if [ "$FFMPEG" = minimal ]; then
  # Only what shairport-sync decodes and bridge.py encodes. Shared libraries, so that it stays replaceable (LGPL).
  fetch FFmpeg FFmpeg "$FFMPEG_VERSION"
  cd "$DEPS/src/FFmpeg"
  ./configure --prefix="$DEPS/ffmpeg" --enable-shared --disable-static --disable-doc --disable-ffplay --disable-ffprobe \
    --disable-network --disable-autodetect --disable-everything --disable-avdevice --disable-swscale \
    --enable-libmp3lame --enable-decoder=aac,alac,pcm_s16be,pcm_s32le --enable-parser=aac \
    --enable-encoder=libmp3lame,flac --enable-demuxer=pcm_s32le --enable-muxer=mp3,flac --enable-protocol=pipe,file \
    --enable-filter=aformat,anull,aresample \
    --extra-cflags="${CFLAGS:-}" --extra-ldflags="${LDFLAGS:-}"
  make -j4
  make install
  export PKG_CONFIG_PATH="$DEPS/ffmpeg/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
  export CFLAGS="-I$DEPS/ffmpeg/include ${CFLAGS:-}" LDFLAGS="-L$DEPS/ffmpeg/lib ${LDFLAGS:-}"
  export LD_LIBRARY_PATH="$DEPS/ffmpeg/lib"
  cp "$DEPS/ffmpeg/bin/ffmpeg" "$DEPS/bin/"
fi

fetch mikebrady nqptp "$NQPTP_VERSION"
cd "$DEPS/src/nqptp"
autoreconf -fi
./configure
make -j4
cp nqptp "$DEPS/bin/"

fetch mikebrady shairport-sync "$SHAIRPORT_VERSION"
cd "$DEPS/src/shairport-sync"
git apply "$ROOT/patches/shairport-sync-info-plist.patch"
autoreconf -fi
# shellcheck disable=SC2086  # MDNS holds several options
./configure $MDNS --with-ssl=openssl --with-airplay-2 --with-stdout --with-soxr --with-metadata
make -j4
cp shairport-sync "$DEPS/bin/"

"$DEPS/bin/shairport-sync" -V
"$DEPS/bin/nqptp" -V
