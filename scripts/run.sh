#!/bin/sh
# make seed | verify | screenshots
set -eu
. "$(dirname "$0")/lib.sh"
cd "$STACK"
export PYTHONDONTWRITEBYTECODE=1
case "$1" in
  seed) nice -n 10 "$INGEST_PY" scripts/seed.py ;;
  verify) nice -n 10 "$INGEST_PY" scripts/verify.py ;;
  screenshots)
    # Playwright is only loaded as a library (never installed here, never from a beta-sonoran checkout).
    PW=${PLAYWRIGHT_LIB:-$HOME/code/bnb-site/node_modules/playwright}
    NODE_PATH= PLAYWRIGHT_LIB="$PW" nice -n 10 node scripts/screenshots.mjs ;;
  *) echo "usage: $0 seed|verify|screenshots"; exit 2 ;;
esac
