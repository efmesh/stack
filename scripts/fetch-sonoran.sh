#!/bin/sh
# Put the pinned Sonoran release in vendor/sonoran, byte for byte, from the local clone (no network, no
# change to the clone). The ref is in vendor/sonoran.REF. Never a beta-sonoran* directory.
set -eu
STACK=$(cd "$(dirname "$0")/.." && pwd)
SRC=${SONORAN_CLONE:-$HOME/code/sonoran}
REF=$(awk '{print $1}' "$STACK/vendor/sonoran.REF")
SHA=$(awk '{print $2}' "$STACK/vendor/sonoran.REF")
case "$SRC" in *beta-sonoran*) echo "refusing a beta-sonoran directory"; exit 2 ;; esac
[ "$(git -C "$SRC" rev-parse "$REF^{commit}")" = "$SHA" ] || { echo "tag $REF does not point at $SHA in $SRC"; exit 1; }
rm -rf "$STACK/vendor/sonoran"
git -C "$SRC" archive --format=tar --prefix=sonoran/ "$SHA" | tar -x -C "$STACK/vendor/"
echo "vendor/sonoran = $REF ($SHA)"
