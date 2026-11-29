#!/bin/sh
# One file holding the whole bridge: extracted once, then run from a cache.
set -e
VERSION=@VERSION@
ID=@ID@
SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
BASE=${CACHE_DIRECTORY:-${XDG_CACHE_HOME:-${HOME:-/tmp}/.cache}/airplay2-sonos-bridge}
DIR=$BASE/$VERSION-$ID
command -v python3 >/dev/null || { echo "airplay2-sonos-bridge needs python3" >&2; exit 1; }
if [ ! -f "$DIR/bridge.py" ]; then
  mkdir -p "$BASE"
  TMP=$(mktemp -d "$BASE/.extract.XXXXXX")
  tail -n +"$(awk '/^__ARCHIVE__$/{print NR + 1; exit}' "$SELF")" "$SELF" | tar -xz -C "$TMP" --strip-components 1
  # older versions go, this one appears in one move
  find "$BASE" -mindepth 1 -maxdepth 1 ! -name "$(basename "$TMP")" -exec rm -rf {} +
  mv "$TMP" "$DIR"
fi
BRIDGE_EXECUTABLE=$SELF BRIDGE_HOME=${BRIDGE_HOME:-$(dirname "$SELF")} exec python3 "$DIR/bridge.py" "$@"
__ARCHIVE__
