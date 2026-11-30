#!/usr/bin/env bash
# poll-loop.sh - run a watch's poll on a 6-hour cadence (decision D3/D4 cadence).
#
# Local-only, no init system required: it polls now, then sleeps to the next
# multiple of the interval from the top of the hour, so the schedule is stable
# across restarts and drift-free. A failed poll (including a failed canary)
# logs loudly and retries at the next boundary; it never kills the monitor.
#
# Usage:
#   flightwatch/poll-loop.sh [watch-file] [interval-hours] [store] [python]
#
#   flightwatch/poll-loop.sh                    # watch #1 defaults
#   flightwatch/poll-loop.sh watches/x.yaml 6   # custom watch, 6h cadence
#
# The equivalent schedule in a cron tab (one line per watch) is documented in
# README.md under "Scheduling"; both produce the same poll.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

WATCH="${1:-$REPO_ROOT/watches/fra-sfo.yaml}"
INTERVAL_HOURS="${2:-6}"
STORE="${3:-$REPO_ROOT/data/prices.db}"
PYTHON="${4:-python3}"

log() { echo "[poll-loop $(date -u +%FT%TZ)] $*" >&2; }

poll_once() {
  # Exit 3 is a failed canary: source broken, LOUD, retry next boundary.
  # Exit 2 is a config/schema error: not transient, so the loop stops and a
  # human (or firstmate) must fix the watch file or the store.
  "$PYTHON" -m flightwatch.cli poll --watch "$WATCH" --store "$STORE" --timeout 90
}

run_poll() {
  if poll_once; then
    log "poll ok"
    return 0
  fi
  rc=$?
  case "$rc" in
    2) log "poll exited 2 (config/store error) - stopping; fix the watch or store and restart"; return 2 ;;
    3) log "poll exited 3 (canary failed: the source is broken or unreachable) - retrying next boundary" ;;
    *) log "poll exited $rc - retrying next boundary" ;;
  esac
  return 0
}

sleep_to_next_boundary() {
  # Next multiple of INTERVAL_HOURS on the local clock, rounded forward.
  local now_epoch period next wait_s
  now_epoch="$(date +%s)"
  period=$(( INTERVAL_HOURS * 3600 ))
  next=$(( ((now_epoch / period) + 1) * period ))
  wait_s=$(( next - now_epoch ))
  log "next poll at $(date -u -d "@$next" +%FT%TZ) (sleeping ${wait_s}s)"
  # Sleep in chunks so a Ctrl-C or kill interrupts promptly.
  while [ "$wait_s" -gt 0 ]; do
    local chunk=$wait_s
    [ "$chunk" -gt 300 ] && chunk=300
    sleep "$chunk" || return 2
    wait_s=$(( wait_s - chunk ))
  done
}

log "watch=$WATCH interval=${INTERVAL_HOURS}h store=$STORE"
while :; do
  run_poll
  [ $? -eq 2 ] && break
  sleep_to_next_boundary || break
done
exit 0
