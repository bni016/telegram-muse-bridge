#!/usr/bin/env bash
# Queue-wake hook: runs every 5s (scheduler minimum), rechecks every
# 0.1s inside that window, claims ONE request for ONE agent worker.
# Idle = silent, zero agent tokens. Up to MAX_WORKERS in parallel;
# a claim older than 180s means that worker died: request requeues.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"  # provides wake()/silent(); adapt if needed

BRIDGE="${BRIDGE_DIR:-$HOME/telegram-bridge}"
QUEUE="$BRIDGE/queue"
MAX_WORKERS="${MAX_WORKERS:-5}"
mkdir -p "$QUEUE"/{requests,replies,claims,outbound,failed,media}

# Keep the daemon alive; identity-check the pid before trusting it
# (a stale pidfile can point at a reused pid). Restart if dead, or
# alive but heartbeat stale >75s (hung).
(
  flock -n 9 || exit 0
  pid=""; [ -f "$BRIDGE/daemon.pid" ] && pid=$(cat "$BRIDGE/daemon.pid" 2>/dev/null || true)
  is_daemon() {
    case "$1" in ''|*[!0-9]*) return 1 ;; esac
    kill -0 "$1" 2>/dev/null || return 1
    _cmd=$(tr '\0' ' ' 2>/dev/null < "/proc/$1/cmdline" || true)
    case "$_cmd" in "python3 $BRIDGE/daemon.py "*|"python3 $BRIDGE/daemon.py") return 0 ;;
      *) return 1 ;; esac
  }
  if ! is_daemon "$pid"; then
    for _d in /proc/[0-9]*; do
      _cmd=$({ tr '\0' ' ' < "$_d/cmdline"; } 2>/dev/null || true)
      case "$_cmd" in "python3 $BRIDGE/daemon.py "*)
        pid=${_d#/proc/}; echo "$pid" > "$BRIDGE/daemon.pid" 2>/dev/null || true; break ;; esac
    done
  fi
  heartbeat=0
  [ -f "$BRIDGE/heartbeat" ] && heartbeat=$(cat "$BRIDGE/heartbeat" 2>/dev/null || echo 0)
  case "$heartbeat" in ''|*[!0-9]*)
    heartbeat=$(stat -c %Y "$BRIDGE/heartbeat" 2>/dev/null || echo 0) ;; esac
  now_s=$(date +%s)
  if is_daemon "$pid" && [ "$heartbeat" -gt 0 ] && [ $((now_s - heartbeat)) -gt 75 ]; then
    kill "$pid" 2>/dev/null || true
    for _w in $(seq 1 50); do is_daemon "$pid" || break; sleep 0.1; done
    is_daemon "$pid" && kill -9 "$pid" 2>/dev/null || true
    pid=""
  fi
  if ! is_daemon "$pid"; then
    setsid python3 "$BRIDGE/daemon.py" >>"$BRIDGE/daemon.log" 2>&1 </dev/null 9>&- &
    echo $! > "$BRIDGE/daemon.pid" 2>/dev/null || true
  fi
) 9>"$BRIDGE/daemon.lock" || true  # daemon care never blocks claiming

shopt -s nullglob
ids=()
exec 8>"$QUEUE/claims.lock"
for _try in $(seq 1 50); do
  flock 8
  now=$(date +%s); active=0; claimed=" "
  for claim in "$QUEUE"/claims/*.claim; do
    claim_id=$(basename "$claim" .claim)
    if [ ! -f "$QUEUE/requests/$claim_id.json" ]; then
      orphan_at=$(stat -c %Y "$claim" 2>/dev/null || echo 0)
      [ $((now - orphan_at)) -ge 60 ] && rm -f "$claim"
      continue
    fi
    [ -f "$QUEUE/replies/$claim_id.json" ] && continue
    claimed_at=$(stat -c %Y "$claim" 2>/dev/null || echo 0)
    if [ $((now - claimed_at)) -lt 180 ]; then
      active=$((active + 1)); claimed="$claimed$claim_id "
    else
      rm -f "$claim"  # stale claim: worker died, request requeues
    fi
  done
  if [ "$active" -lt "$MAX_WORKERS" ]; then
    req_files=("$QUEUE"/requests/*.json)
    if [ "${#req_files[@]}" -gt 0 ]; then
      while IFS= read -r req; do
        [ -n "$req" ] || continue
        id=$(basename "$req" .json)
        [ -f "$QUEUE/replies/$id.json" ] && continue
        case "$claimed" in *" $id "*) continue ;; esac
        if ( set -o noclobber; echo "$now" > "$QUEUE/claims/$id.claim" ) 2>/dev/null; then
          ids+=("$id"); break
        fi
      done <<EOF
$(ls -t -r "${req_files[@]}" 2>/dev/null || true)
EOF
    fi
  fi
  flock -u 8
  [ "${#ids[@]}" -gt 0 ] && break
  [ "$_try" -lt 50 ] && sleep 0.1
done
exec 8>&-

if [ "${#ids[@]}" -eq 0 ]; then
  silent "no new telegram requests" '{}'
else
  joined=$(IFS=,; echo "${ids[*]}")
  wake "new telegram message" "{\"request_ids\":\"$joined\"}"
fi
