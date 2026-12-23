#!/bin/sh
# Local bring-up: containers (load-gated, one at a time, memory-limited), then the native processes.
set -eu
. "$(dirname "$0")/lib.sh"
cd "$STACK"

[ -f vendor/sonoran/docker-compose.yml ] || sh scripts/fetch-sonoran.sh
[ -x "$SVENV/bin/sonoran-api" ] || (cd vendor/sonoran && UV_PROJECT_ENVIRONMENT="$SVENV" uv sync --frozen --no-dev --python 3.13)
"$INGEST_PY" scripts/init.py --mode local

for s in $LOCAL_SERVICES; do
  waitload
  dc up -d --no-deps "$s"
done

echo "waiting for timescaledb to be healthy"
i=0; until [ "$(docker inspect -f '{{.State.Health.Status}}' efmesh-timescaledb-1 2>/dev/null)" = healthy ]; do
  i=$((i + 1)); [ $i -gt 90 ] && { echo "FAIL timescaledb not healthy"; dc logs --tail 20 timescaledb; exit 1; }; sleep 2; done

sh scripts/native.sh start
sh scripts/native.sh status
