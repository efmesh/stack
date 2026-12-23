#!/bin/sh
# Native (host) processes of the local stack: Sonoran migrate + DB cleanup loop, efmesh-ingest (with the
# sanitized Sonoran feed), Sonoran ingest/web/jobs.
#   sh scripts/native.sh start|stop|status
# Logs: .run/logs/<name>.log. PIDs: .run/pids/<name>.pid. All bind 127.0.0.1 only.
set -eu
. "$(dirname "$0")/lib.sh"
LOGS="$RUN/logs"; PIDS="$RUN/pids"
SE="$INGEST_PY $STACK/scripts/sonoran_env.py"
STAMP="$RUN/stamps/sonoran-cleanup.ok"

running() { [ -f "$PIDS/$1.pid" ] && kill -0 "$(cat "$PIDS/$1.pid")" 2>/dev/null; }

spawn() {  # spawn <name> <cwd> <cmd...>
  n=$1; d=$2; shift 2
  running "$n" && { echo "$n already running"; return 0; }
  (cd "$d" || exit 1; nohup nice -n 5 "$@" >"$LOGS/$n.log" 2>&1 & echo $! >"$PIDS/$n.pid")
  echo "started $n (pid $(cat "$PIDS/$n.pid"))"
}

wait_log() {  # wait_log <name> <pattern> <secs>
  i=0; until grep -q "$2" "$LOGS/$1.log" 2>/dev/null; do
    i=$((i + 1)); [ $i -gt $(($3 * 2)) ] && { echo "FAIL $1: no '$2' in $3 s"; tail -20 "$LOGS/$1.log"; return 1; }
    running "$1" || { echo "FAIL $1 exited"; tail -20 "$LOGS/$1.log"; return 1; }
    sleep 0.5; done
}

start() {
  mkdir -p "$LOGS" "$PIDS"
  # Sonoran: schema + roles + retention policies (once). Then its DB cleanup (scripts/sonoran_cleanup.py:
  # nothing older than 24 h, no node unheard for 24 h) once, and every 10 min after that: each clean run
  # touches .run/stamps/sonoran-cleanup.ok, and efmesh-ingest feeds Sonoran only while that stamp is
  # under 2 h old (fail closed).
  echo "sonoran migrate"
  (cd "$STACK/vendor/sonoran" && $SE migrate -- "$SVENV/bin/alembic" upgrade head) >"$LOGS/sonoran-migrate.log" 2>&1 \
    || { echo "FAIL migrate"; tail -30 "$LOGS/sonoran-migrate.log"; exit 1; }
  "$INGEST_PY" "$STACK/scripts/sonoran_cleanup.py" --stamp "$STAMP" >"$LOGS/sonoran-cleanup-first.log" 2>&1 \
    || { echo "FAIL first sonoran cleanup (no stamp: the Sonoran feed stays off)"; cat "$LOGS/sonoran-cleanup-first.log"; exit 1; }
  spawn sonoran-cleanup "$RUN" env PYTHONDONTWRITEBYTECODE=1 "$INGEST_PY" "$STACK/scripts/sonoran_cleanup.py" \
    --stamp "$STAMP" --every 600

  # efmesh-ingest: TLS verified against the stack CA, busy JSON in the PRIVATE .run/internal (0750),
  # status endpoint on 127.0.0.1:18787 with a token. Run from its own repo, writing nothing there.
  # Organiser heat export (heat.py, k >= 5, no ids) in .run/internal/organiser (0750), the ONLY directory the
  # organiser container mounts (read-only); busy.json and stats.json stay one level up, out of its sight.
  # --sanitize-root EFS: the ONLY feed Sonoran reads (positions <= 19 bits + stripped NodeInfo, daily
  # pseudonyms, decoded; efmesh-ingest sanitize.py).
  spawn efmesh-ingest "$INGEST_DIR" env PYTHONDONTWRITEBYTECODE=1 "$INGEST_PY" -m efmesh_ingest.run \
    --host 127.0.0.1 --port 18883 --cafile "$RUN/certs/ca.crt" --user ingest \
    --password-file "$RUN/secrets/ingest.pw" --db "$RUN/ingest/efmesh.db" \
    --stages "$INGEST_DIR/config/stages.fake.geojson" --busy-json "$RUN/internal/busy.json" \
    --stats-json "$RUN/internal/stats.json" --heat-json "$RUN/internal/organiser/heat.json" --interval 10 --flush-seconds 1 --festival-end "$FESTIVAL_END" \
    --status-port 18787 --status-token-file "$RUN/secrets/status.token" \
    --sanitize-root EFS --sanitize-cleanup-stamp "$STAMP"
  wait_log efmesh-ingest "subscribed to 6 topics" 30

  spawn sonoran-ingest "$RUN/sonoran-cwd" $SE ingest -- "$SVENV/bin/sonoran-ingest"
  spawn sonoran-web "$RUN/sonoran-cwd" $SE web -- "$SVENV/bin/sonoran-api"
  spawn sonoran-jobs "$RUN/sonoran-cwd" $SE jobs -- "$SVENV/bin/sonoran-jobs"
  i=0; until curl -sf http://127.0.0.1:18000/health >/dev/null; do
    i=$((i + 1)); [ $i -gt 60 ] && { echo "FAIL sonoran-web /health"; tail -20 "$LOGS/sonoran-web.log"; exit 1; }
    sleep 1; done
  echo "sonoran-web healthy on http://127.0.0.1:18000"
}

stop() {
  for n in sonoran-jobs sonoran-web sonoran-ingest efmesh-ingest sonoran-cleanup; do
    if running "$n"; then
      # macOS framework Pythons re-spawn themselves (Python.app), so stop the children too.
      p=$(cat "$PIDS/$n.pid"); pkill -TERM -P "$p" 2>/dev/null || true; kill -TERM "$p" 2>/dev/null || true
      i=0; while kill -0 "$p" 2>/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i + 1)); done
      kill -0 "$p" 2>/dev/null && { pkill -KILL -P "$p" 2>/dev/null; kill -KILL "$p" 2>/dev/null; } || true
      echo "stopped $n"
    fi
    rm -f "$PIDS/$n.pid"
  done
}

status() {
  for n in efmesh-ingest sonoran-cleanup sonoran-ingest sonoran-web sonoran-jobs; do
    if running "$n"; then
      p=$(cat "$PIDS/$n.pid")
      kids=$(pgrep -P "$p" | paste -sd, -)
      # phys_footprint (what macOS charges the process; ps RSS leaves out compressed pages)
      mb=0; for q in $p $(echo "$kids" | tr , ' '); do
        f=$(footprint -p "$q" 2>/dev/null | awk '/phys_footprint:/ {v=$2; u=$3; if (u ~ /^K/) v/=1024; if (u ~ /^G/) v*=1024; print int(v); exit}')
        mb=$((mb + ${f:-0})); done
      echo "$n: running (${mb} MB footprint)"
    else echo "$n: stopped"; fi
  done
}

case "${1:-}" in start) start ;; stop) stop ;; status) status ;; *) echo "usage: $0 start|stop|status"; exit 2 ;; esac
