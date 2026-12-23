#!/bin/sh
# Tail container logs and the native logs together (Ctrl-C to stop). LINES=n for more history.
. "$(dirname "$0")/lib.sh"
dc logs --tail "${LINES:-20}" -f $LOCAL_SERVICES &
trap 'kill $! 2>/dev/null' EXIT INT TERM
tail -n "${LINES:-20}" -F "$RUN"/logs/*.log
