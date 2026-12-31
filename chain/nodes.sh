#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Start / stop the chain test's EF meshtasticd nodes (efmesh-firmware ef27, macOS native build).
#   chain/nodes.sh up A B C ...   one node per name, TCP API on 127.0.0.1:(4440 + position), fresh state
#   chain/nodes.sh down           stop every node this script started (by PID) and delete their state
# No radio, no RF, no UDP: each node runs SimRadio under efmesh-app's sim/ef/loopback.sb (outbound only to
# localhost, inbound only on localhost, no Bonjour) and nice 15, with efmesh-app's sim/ef/node.yaml
# (EnableUDP false, Lora Module sim). No -s flag: "-s" (force_simradio) also turns PKI off for direct messages
# (Router.cpp wouldEncryptWithPKC), and the chain checks that DMs go PKI-encrypted. State and logs: $EFCHAIN_DIR/<name>/ (default $TMPDIR/efchain).
set -eu
here=$(cd "$(dirname "$0")" && pwd); stack=$(cd "$here/.." && pwd)
app=${EFMESH_APP_DIR:-$(cd "$stack/../efmesh-app" && pwd)}
bin=${EF_MESHTASTICD:-$(cd "$stack/.." && pwd)/efmesh-firmware/.pio/build/native-macos/meshtasticd}
dir=${EFCHAIN_DIR:-${TMPDIR:-/tmp}/efchain}
cmd=${1:-}; [ $# -gt 0 ] && shift
case "$cmd" in
up)
  [ -x "$bin" ] || { echo "no EF meshtasticd at $bin (build efmesh-firmware ef27: pio run -e native-macos)" >&2; exit 2; }
  load=$(sysctl -n vm.loadavg | awk '{print $2}')
  awk "BEGIN{exit !($load < 12)}" || { echo "1-min load $load >= 12: not starting nodes now" >&2; exit 2; }
  i=0
  for n in "$@"; do
    i=$((i + 1)); port=$((4440 + i)); mac=$(printf '02:EF:C4:00:00:%02X' "$i")
    if [ -f "$dir/$n/pid" ] && kill -0 "$(cat "$dir/$n/pid")" 2>/dev/null; then echo "node $n already running"; continue; fi
    rm -rf "$dir/$n"; mkdir -p "$dir/$n/fs"
    echo "$port" >"$dir/$n/port"
    nohup nice -n 15 sandbox-exec -f "$app/sim/ef/loopback.sb" "$bin" -c "$app/sim/ef/node.yaml" -p "$port" \
      -h "$mac" --fsdir="$dir/$n/fs" >"$dir/$n/log" 2>&1 &
    echo $! >"$dir/$n/pid"
  done
  for n in "$@"; do
    j=0
    until grep -q "API server listen on TCP port" "$dir/$n/log" 2>/dev/null; do
      j=$((j + 1)); [ $j -gt 60 ] && { echo "node $n did not start" >&2; tail -20 "$dir/$n/log" >&2; exit 1; }
      sleep 0.5
    done
    echo "node $n on 127.0.0.1:$(cat "$dir/$n/port") (pid $(cat "$dir/$n/pid"))"
  done ;;
down)
  [ -d "$dir" ] || { echo "no chain nodes"; exit 0; }
  for p in "$dir"/*/pid; do
    [ -f "$p" ] || continue
    pid=$(cat "$p"); kill "$pid" 2>/dev/null || true; k=0
    while kill -0 "$pid" 2>/dev/null && [ $k -lt 20 ]; do sleep 0.25; k=$((k + 1)); done
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$p"
  done
  [ "${1:-}" = "--keep" ] || rm -rf "$dir"
  echo "chain nodes stopped" ;;
*) echo "usage: $0 up <names...> | down [--keep]" >&2; exit 2 ;;
esac
