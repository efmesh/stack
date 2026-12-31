#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# The whole EF Mesh chain in one local run (`make chain`): EF-setup nodes -> mesh -> squad -> phone uplink
# -> broker ACL/TLS -> efmesh-ingest -> msh/EFS -> Sonoran, plus the negative checks. See chain/README.md.
#   sh chain/run.sh [--keep-stack]     results: .run/chain/chain.json, log .run/chain/chain.log
# Starts the local stack if it isn't up (make up) and stops it again afterwards unless --keep-stack (or it was
# already running). Takes the shared sim lock for the run; stops every node it started.
set -eu
. "$(dirname "$0")/../scripts/lib.sh"
cd "$STACK"
SETUP_DIR=${EFMESH_SETUP_DIR:-$(cd "$STACK/../efmesh-setup" && pwd)}
OUT="$RUN/chain"; mkdir -p "$OUT"
export EFCHAIN_DIR=${EFCHAIN_DIR:-${TMPDIR:-/tmp}/efchain}
LOCK=/private/tmp/efmesh-sim.lock
NODES="A B C D E O G"

waitload
mkdir "$LOCK" 2>/dev/null || { echo "sim lock held by: $(cat "$LOCK/owner" 2>/dev/null)"; exit 3; }
echo "chain $(date +%H:%M)" >"$LOCK/owner"
started_stack=0
cleanup() {
  rm -rf "$OUT/logs"; mkdir -p "$OUT/logs"
  for n in $NODES; do cp "$EFCHAIN_DIR/$n/log" "$OUT/logs/$n.log" 2>/dev/null || true; done
  sh "$STACK/chain/nodes.sh" down >/dev/null 2>&1 || true
  [ $started_stack = 1 ] && sh "$STACK/scripts/down.sh" >/dev/null 2>&1 || true
  rm -rf "$LOCK"
}
trap cleanup EXIT INT TERM

if ! curl -sf http://127.0.0.1:18000/health >/dev/null 2>&1 || ! sh scripts/native.sh status 2>/dev/null | grep -q "efmesh-ingest: running"; then
  [ "${1:-}" = "--keep-stack" ] || started_stack=1
  sh scripts/up.sh
fi

sh chain/nodes.sh up $NODES
# EF setup on every node with efmesh-setup's own rules: A makes a squad, B joins from A's invite link,
# C D E G set up without a squad (G then as a camp gateway), O ticks "don't share".
node chain/setup.mjs --port "$(cat "$EFCHAIN_DIR/A/port")" --new-squad trail-crew >"$EFCHAIN_DIR/A.json"
invite=$("$INGEST_PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["invite"])' "$EFCHAIN_DIR/A.json")
node chain/setup.mjs --port "$(cat "$EFCHAIN_DIR/B/port")" --invite "$invite" >"$EFCHAIN_DIR/B.json"
for n in C D E; do node chain/setup.mjs --port "$(cat "$EFCHAIN_DIR/$n/port")" >"$EFCHAIN_DIR/$n.json"; done
# G: a camp gateway (trusted, msh/EFT; chain.py binds the test camp login to its node id for the run)
node chain/setup.mjs --port "$(cat "$EFCHAIN_DIR/G/port")" --root msh/EFT >"$EFCHAIN_DIR/G.json"
node chain/setup.mjs --port "$(cat "$EFCHAIN_DIR/O/port")" --no-share >"$EFCHAIN_DIR/O.json"
"$INGEST_PY" -c 'import json,sys; d=sys.argv[1]; print(json.dumps({n: json.load(open(f"{d}/{n}.json")) for n in sys.argv[2:]}))' \
  "$EFCHAIN_DIR" $NODES >"$EFCHAIN_DIR/setup.json"

rc=0
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$INGEST_PY" chain/chain.py --setup "$EFCHAIN_DIR/setup.json" --dir "$EFCHAIN_DIR" \
  --json "$OUT/chain.json" >"$OUT/chain.log" 2>&1 || rc=$?
cat "$OUT/chain.log"
exit $rc
