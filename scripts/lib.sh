# Sourced by the scripts. Paths, compose wrapper and the load gate.
# EFMESH_STACK: set by the Makefile, whose `sh -c` recipes have $0 = "sh" (so dirname "$0" would be wrong).
STACK=${EFMESH_STACK:-$(cd "$(dirname "$0")/.." && pwd)}
RUN="$STACK/.run"
INGEST_DIR=${EFMESH_INGEST_DIR:-$(cd "$STACK/../efmesh-ingest" && pwd)}
BROKER_DIR=${EFMESH_BROKER_DIR:-$(cd "$STACK/../efmesh-broker" && pwd)}
INGEST_PY="$INGEST_DIR/.venv/bin/python"
SVENV="$STACK/.venv-sonoran"
export EFMESH_INGEST_DIR="$INGEST_DIR" EFMESH_BROKER_DIR="$BROKER_DIR"
LOCAL_SERVICES="broker site router organiser timescaledb"
# The local organiser container runs as this user (compose.local.yml: virtiofs shows macOS owners).
export LOCAL_UID=${LOCAL_UID:-$(id -u)} LOCAL_GID=${LOCAL_GID:-$(id -g)}
# Local only: the compose model refuses to load without it (no default in compose.yml, on purpose).
# EF 2027 is June 24-27; the last day is the 27th.
export FESTIVAL_END=${FESTIVAL_END:-2027-06-27}

# --profile organiser: the organiser web server is part of the local stack (down/ps/logs must see it too).
dc() { docker compose --project-directory "$STACK" -f "$STACK/compose.yml" -f "$STACK/compose.local.yml" --profile organiser "$@"; }

# Shared Mac: wait until the 1-min load average is under 12 before anything starts a container
# (up to 30 min, then give up).
waitload() {
  waited=0
  while :; do
    l=$(sysctl -n vm.loadavg | awk '{print $2}')
    awk "BEGIN{exit !($l < 12)}" && return 0
    [ $waited -ge 1800 ] && { echo "ABORT: load $l >= 12 for 30 min" >&2; exit 3; }
    echo "load $l >= 12, waiting 30 s"; sleep 30; waited=$((waited + 30))
  done
}
