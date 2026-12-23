#!/bin/sh
# Stop the native processes and remove this stack's containers and networks (named volumes kept;
# `sh scripts/down.sh --volumes` also deletes the TimescaleDB volume, i.e. all Sonoran data).
set -eu
. "$(dirname "$0")/lib.sh"
sh "$STACK/scripts/native.sh" stop
if [ "${1:-}" = "--volumes" ]; then dc down --remove-orphans --volumes; rm -rf "$RUN/ingest" "$RUN/internal" "$RUN/seed-plan.json"
else dc down --remove-orphans; fi
