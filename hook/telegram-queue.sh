#!/usr/bin/env bash
# telegram-queue.sh — Muse hook polling script (detector)
#
# Poll the VPS gateway's counts-only GET /peek (queue counts, merged
# bus counts under .bus, DB epoch) and decide whether Muse should
# wake an agent turn. This script is the "doorbell": it runs under
# Muse's hook runtime, holds no credentials, and never reads message
# content.
#
# Install: cp hook/telegram-queue.sh ~/hooks/scripts/telegram-queue.sh
# then register it (hook/README.md): poll_interval_secs=5, prompt
# from hook/hook-prompt.md. Dry-run first, then enable.
#
# Contract: source "$HATCH_HOOK_RUNTIME" provides log/silent/wake;
# every run ends with exactly one silent/wake decision, even on
# network errors (fail-silent). State lives in ~/hooks/state/; dry
# runs (HATCH_HOOK_DRY_RUN=1) must not write state.
#
# Wake logic (state: last_waked_max, last_waked_task_id,
# last_wake_at, epoch; a wake records current watermarks because
# the worker drains queue+bus in one turn):
#   - Epoch changed (gateway DB rebuilt): reset watermarks, wake at
#     once when anything is pending.
#   - max_seq or bus max_task_id advanced -> wake, 15s cooldown.
#   - Pending work but no wake for 600s -> wake (turn may have died).
#   - Processing rows past lease -> wake after 120s.
#   - Anything inconclusive -> silent.
#
# Multi-bridge: TELEGRAM_BRIDGE_CONFIG (config path) and
# TELEGRAM_BRIDGE_NAME (state file name) per hook.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

CONFIG="${TELEGRAM_BRIDGE_CONFIG:-$HOME/workspace/muse-telegram-bridge/tools/config.json}"
case "$CONFIG" in
  "~") CONFIG="$HOME" ;;
  "~/"*) CONFIG="$HOME/${CONFIG#\~/}" ;;
esac
BRIDGE_NAME="${TELEGRAM_BRIDGE_NAME:-default}"
if ! [[ "$BRIDGE_NAME" =~ ^[A-Za-z0-9._-]+$ ]]; then
  log "invalid_bridge_name" '{}'
  silent "invalid TELEGRAM_BRIDGE_NAME" '{}'
  exit 0
fi
STATE_DIR="$HOME/hooks/state"
STATE="$STATE_DIR/telegram-queue-$BRIDGE_NAME.json"
if ! mkdir -p "$STATE_DIR" 2>/dev/null; then
  log "state_dir_unavailable" '{}'
  silent "hook state directory unavailable" '{}'
  exit 0
fi

# Read config + URL-encode client_id/bot_id in one jq invocation.
BASE=""
PEEK_QS=""
if [ -f "$CONFIG" ]; then
  {
    read -r BASE || true
    read -r PEEK_QS || true
  } < <(
    jq -r '
      ((.gateway_base_url // "") | tostring | gsub("[\r\n]"; "")),
      ([ (if (.client_id // "") != "" then "client_id=" + ((.client_id | tostring) | @uri) else empty end),
         (if (.bot_id // "") != "" then "bot_id=" + ((.bot_id | tostring) | @uri) else empty end)
       ] | if length > 0 then "?" + join("&") else "" end)
    ' "$CONFIG" 2>/dev/null || true
  )
fi
while [ "${BASE%/}" != "$BASE" ]; do BASE="${BASE%/}"; done

if [ -z "$BASE" ]; then
  log "config_missing" '{}'
  silent "bridge base url not configured" '{}'
  exit 0
fi

# A loopback gateway must never be routed through a proxy (Muse
# VMs set https_proxy). Exact host match only.
HOSTPORT="${BASE#*://}"
HOSTPORT="${HOSTPORT%%/*}"
HOSTPORT="${HOSTPORT##*@}"
if [[ "$HOSTPORT" == \[*\]* ]]; then
  HOST="${HOSTPORT#\[}"
  HOST="${HOST%%\]*}"
else
  HOST="${HOSTPORT%%:*}"
fi
HOST="$(printf '%s' "$HOST" | tr '[:upper:]' '[:lower:]')"
CURL_PROXY_ARGS=()
if [ "$HOST" = "localhost" ] || [ "$HOST" = "::1" ] \
   || [[ "$HOST" =~ ^127\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  CURL_PROXY_ARGS=(--noproxy '*')
fi

PEEK="$(curl --fail --silent --max-time 3 ${CURL_PROXY_ARGS[@]+"${CURL_PROXY_ARGS[@]}"} "$BASE/peek$PEEK_QS" 2>/dev/null || true)"
PEEK_OK=""
PENDING=0
STALE=0
MAXID=0
BUS_PENDING=0
BUS_DONE=0
BUS_STALE=0
BUS_MAXID=0
BUS_REPORT_ID=0
BUS_REPORT_AT=0
EPOCH_JSON="null"
if [ -n "$PEEK" ]; then
  {
    read -r PEEK_OK || true
    if [ "$PEEK_OK" = "1" ]; then
      read -r PENDING || true
      read -r STALE || true
      read -r MAXID || true
      read -r BUS_PENDING || true
      read -r BUS_DONE || true
      read -r BUS_STALE || true
      read -r BUS_MAXID || true
      read -r BUS_REPORT_ID || true
      read -r BUS_REPORT_AT || true
      read -r EPOCH_JSON || true
    fi
  } < <(
    printf '%s' "$PEEK" | jq -r '
      def num: if type == "number" then floor else 0 end;
      if type == "object" and .ok == true then
        "1",
        (.pending | num),
        (.stale_processing | num),
        (.max_seq | num),
        (.bus.pending_tasks | num),
        (.bus.done_unreported | num),
        (.bus.stale_tasks | num),
        (.bus.max_task_id | num),
        (.bus.max_report_id | num),
        (.bus.max_report_at | num),
        ((.epoch // null) | tojson)
      else empty end
    ' 2>/dev/null || true
  )
fi
if [ "$PEEK_OK" != "1" ]; then
  log "peek_failed" '{}'
  silent "gateway peek unreachable or invalid" '{}'
  exit 0
fi

LAST_WAKED=0
LAST_WAKED_TASK=0
LAST_WAKED_REPORT_ID=0
LAST_WAKED_REPORT_AT=0
LAST_WAKE_AT=0
STATE_EPOCH_JSON="null"
if [ -f "$STATE" ]; then
  {
    read -r _state_ok || true
    if [ "${_state_ok:-}" = "1" ]; then
      read -r LAST_WAKED || true
      read -r LAST_WAKED_TASK || true
      read -r LAST_WAKED_REPORT_ID || true
      read -r LAST_WAKED_REPORT_AT || true
      read -r LAST_WAKE_AT || true
      read -r STATE_EPOCH_JSON || true
    fi
  } < <(
    jq -r '
      def num: if type == "number" then floor else 0 end;
      if type == "object" then
        "1",
        (.last_waked_max | num),
        (.last_waked_task_id | num),
        (.last_waked_report_id | num),
        (.last_waked_report_at | num),
        (.last_wake_at | num),
        ((.epoch // null) | tojson)
      else empty end
    ' "$STATE" 2>/dev/null || true
  )
fi
NOW="$(date +%s)"
ELAPSED=$((NOW - LAST_WAKE_AT))
# A last_wake_at in the future (clock skew) must not suppress wakes.
if [ "$ELAPSED" -lt 0 ]; then ELAPSED=999999; fi

max_int() {
  if [ "$1" -ge "$2" ]; then echo "$1"; else echo "$2"; fi
}

write_state() { # $1=max $2=task $3=report_id $4=report_at $5=wake_at
  [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ] && return 0
  local tmp="$STATE.tmp.$$"
  if jq -cn --argjson max "$1" --argjson task "$2" \
         --argjson rid "$3" --argjson rat "$4" \
         --argjson at "$5" --argjson epoch "$EPOCH_JSON" \
         '{last_waked_max: $max, last_waked_task_id: $task,
           last_waked_report_id: $rid, last_waked_report_at: $rat,
           last_wake_at: $at, epoch: $epoch}' > "$tmp" \
     && mv "$tmp" "$STATE"; then
    return 0
  fi
  rm -f "$tmp" 2>/dev/null || true
}

HAS_WORK=0
if [ "$PENDING" -gt 0 ] || [ "$STALE" -gt 0 ] || [ "$BUS_PENDING" -gt 0 ] \
   || [ "$BUS_DONE" -gt 0 ] || [ "$BUS_STALE" -gt 0 ]; then
  HAS_WORK=1
fi

# Epoch change = gateway DB rebuilt: recorded watermarks belong to
# the old DB. Reset them and wake at once when there is work.
if [ "$EPOCH_JSON" != "$STATE_EPOCH_JSON" ]; then
  if [ "$HAS_WORK" = "1" ]; then
    write_state "$MAXID" "$BUS_MAXID" "$BUS_REPORT_ID" "$BUS_REPORT_AT" "$NOW"
    log "wake" "$PEEK"
    wake "telegram_bridge_epoch_changed" "$PEEK"
  else
    write_state "$MAXID" "$BUS_MAXID" "$BUS_REPORT_ID" "$BUS_REPORT_AT" 0
    silent "gateway epoch changed; state reset, no pending work" "$PEEK"
  fi
  exit 0
fi

REASON=""
if [ "$PENDING" -gt 0 ] && [ "$MAXID" -gt "$LAST_WAKED" ] && [ "$ELAPSED" -ge 15 ]; then
  REASON="telegram_queue_new_messages"
elif [ "$BUS_PENDING" -gt 0 ] && [ "$BUS_MAXID" -gt "$LAST_WAKED_TASK" ] \
     && [ "$ELAPSED" -ge 15 ]; then
  REASON="telegram_bus_task"
elif [ "$BUS_DONE" -gt 0 ] \
     && { [ "$BUS_REPORT_AT" -gt "$LAST_WAKED_REPORT_AT" ] \
          || [ "$BUS_REPORT_ID" -gt "$LAST_WAKED_REPORT_ID" ] \
          || [ "$BUS_MAXID" -gt "$LAST_WAKED_TASK" ]; } \
     && [ "$ELAPSED" -ge 15 ]; then
  REASON="telegram_bus_report"
elif [ "$PENDING" -gt 0 ] && [ "$ELAPSED" -ge 600 ]; then
  REASON="telegram_queue_stale_retry"
elif [ "$STALE" -gt 0 ] && [ "$ELAPSED" -ge 120 ]; then
  REASON="telegram_queue_stale_claim"
elif [ "$BUS_STALE" -gt 0 ] && [ "$ELAPSED" -ge 120 ]; then
  REASON="telegram_bus_stale_task"
elif [ "$BUS_PENDING" -gt 0 ] && [ "$ELAPSED" -ge 600 ]; then
  REASON="telegram_bus_task"
elif [ "$BUS_DONE" -gt 0 ] && [ "$ELAPSED" -ge 600 ]; then
  REASON="telegram_bus_report"
fi

if [ -n "$REASON" ]; then
  write_state \
    "$(max_int "$LAST_WAKED" "$MAXID")" \
    "$(max_int "$LAST_WAKED_TASK" "$BUS_MAXID")" \
    "$(max_int "$LAST_WAKED_REPORT_ID" "$BUS_REPORT_ID")" \
    "$(max_int "$LAST_WAKED_REPORT_AT" "$BUS_REPORT_AT")" \
    "$NOW"
  log "wake" "$PEEK"
  wake "$REASON" "$PEEK"
else
  silent "no new telegram queue messages" "$PEEK"
fi
