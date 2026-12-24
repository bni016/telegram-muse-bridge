#!/usr/bin/env bash
# Generic wake hook: revive daemon if needed, claim up to MAX_WORKERS
# requests atomically, wake the agent worker only when work exists.
# Adapt wake()/silent() to your scheduler runtime, or set WAKE_CMD to a
# command receiving request ids as $1 (comma-separated).
set -euo pipefail
BRIDGE="${BRIDGE_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
QUEUE="$BRIDGE/queue"
MAX_WORKERS="${MAX_WORKERS:-2}"; LEASE="${LEASE:-300}"
mkdir -p "$QUEUE/requests" "$QUEUE/replies" "$QUEUE/claims" "$QUEUE/outbound" "$QUEUE/failed" "$QUEUE/media"
# --- keepalive: restart daemon when dead or heartbeat stale (>75s) ---
(
  flock -n 9 || exit 0
  pid=""; [ -f "$BRIDGE/daemon.pid" ] && pid=$(cat "$BRIDGE/daemon.pid" 2>/dev/null || true)
  is_daemon() {
    case "$1" in ''|*[!0-9]*) return 1 ;; esac
    kill -0 "$1" 2>/dev/null || return 1
    _cmd=$(tr '\0' ' ' 2>/dev/null < "/proc/$1/cmdline" || true)
    case "$_cmd" in *"python3 $BRIDGE/daemon.py"*|*"python3 -u $BRIDGE/daemon.py"*) return 0 ;; *) return 1 ;; esac
  }
  if ! is_daemon "$pid"; then
    for _d in /proc/[0-9]*; do
      if is_daemon "${_d#/proc/}"; then pid=${_d#/proc/}; echo "$pid" > "$BRIDGE/daemon.pid"; break; fi
    done
  fi
  heartbeat=0; [ -f "$BRIDGE/heartbeat" ] && heartbeat=$(stat -c %Y "$BRIDGE/heartbeat" 2>/dev/null || echo 0)
  case "$heartbeat" in ''|*[!0-9]*) heartbeat=0 ;; esac
  now_s=$(date +%s)
  if is_daemon "$pid" && [ "$heartbeat" -gt 0 ] && [ $((now_s - heartbeat)) -gt 75 ]; then
    kill "$pid" 2>/dev/null || true
    for _w in $(seq 1 50); do is_daemon "$pid" || break; sleep 0.1; done
    if is_daemon "$pid"; then kill -9 "$pid" 2>/dev/null || true; fi
    is_daemon "$pid" || pid=""
  fi
  if ! is_daemon "$pid" && [ -f "$BRIDGE/daemon.py" ]; then
    setsid python3 "$BRIDGE/daemon.py" >>"$BRIDGE/daemon.log" 2>&1 </dev/null 9>&- &
    echo $! > "$BRIDGE/daemon.pid"
  fi
) 9>"$BRIDGE/daemon.lock" || true
# --- claim: inner 5s recheck so a message landing just after a poll
# --- is picked up in the same hook run, not 5s later ---
ids=(); exec 8>"$QUEUE/claims.lock"; _waited_ms=0
while [ "$_waited_ms" -lt 5000 ]; do
  _pending=("$QUEUE"/requests/*.json)
  if [ ! -e "${_pending[0]:-}" ]; then sleep 0.05; _waited_ms=$((_waited_ms + 50)); continue; fi
  flock 8; now=$(date +%s); active=0; claimed=" "
  for claim in "$QUEUE"/claims/*.claim; do
    [ -e "$claim" ] || continue
    claim_id=$(basename "$claim" .claim)
    [[ "$claim_id" =~ ^[0-9a-f-]{36}$ ]] || continue
    if [ ! -f "$QUEUE/requests/$claim_id.json" ]; then
      orphan_at=$(stat -c %Y "$claim" 2>/dev/null || echo 0)
      [ $((now - orphan_at)) -ge 60 ] && rm -f "$claim"; continue
    fi
    [ -f "$QUEUE/replies/$claim_id.json" ] && continue
    claimed_at=$(stat -c %Y "$claim" 2>/dev/null || echo 0)
    if [ $((now - claimed_at)) -lt "$LEASE" ]; then active=$((active + 1)); claimed="$claimed$claim_id "; else rm -f "$claim"; fi
  done
  if [ "$active" -lt "$MAX_WORKERS" ]; then
    for req in $(ls -t -r "$QUEUE"/requests/*.json 2>/dev/null || true); do
      id=$(basename "$req" .json)
      [[ "$id" =~ ^[0-9a-f-]{36}$ ]] || continue
      [ -f "$QUEUE/replies/$id.json" ] && continue
      case "$claimed" in *" $id "*) continue ;; esac
      if ( set -o noclobber; echo "$now" > "$QUEUE/claims/$id.claim" ) 2>/dev/null; then
        ids+=("$id"); [ $((active + ${#ids[@]})) -ge "$MAX_WORKERS" ] && break
      fi
    done
  fi
  flock -u 8
  [ "${#ids[@]}" -gt 0 ] && break
  sleep 0.25; _waited_ms=$((_waited_ms + 250))
done
exec 8>&-
if [ "${#ids[@]}" -eq 0 ]; then
  type silent >/dev/null 2>&1 && silent "no new telegram requests" '{}' || true
else
  joined=$(IFS=,; echo "${ids[*]}")
  if type wake >/dev/null 2>&1; then wake "new telegram message" "{\"request_ids\":\"$joined\"}";
  elif [ -n "${WAKE_CMD:-}" ]; then "$WAKE_CMD" "$joined";
  else echo "wake: $joined"; fi
fi
