#!/usr/bin/env bash
# Counts-only Muse detector, one request per poll. No API credentials.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

CONFIG="${TELEGRAM_BRIDGE_CONFIG:-$HOME/workspace/muse-telegram-bridge/tools/config.json}"
if [[ "$CONFIG" == '~/'* ]]; then CONFIG="$HOME/${CONFIG:2}"; fi
BRIDGE_NAME="${TELEGRAM_BRIDGE_NAME:-default}"
if [[ ! "$BRIDGE_NAME" =~ ^[A-Za-z0-9_-]+$ ]]; then
  silent "invalid bridge name" '{}'
  exit 0
fi
BASE="$(jq -er '.worker_base_url | select(type == "string" and startswith("https://"))' "$CONFIG" 2>/dev/null || true)"
if [[ -z "$BASE" ]]; then
  silent "bridge base URL not configured" '{}'
  exit 0
fi

PEEK="$(curl --fail --silent --max-time 4 -- "${BASE%/}/peek" 2>/dev/null || true)"
# Type-check before passing any external value into Bash arithmetic.
READY="$(printf '%s' "$PEEK" | jq -er '
  select(.ok == true)
  | .ready
  | select(type == "number" and . >= 0 and . <= 9007199254740991 and floor == .)
  | tostring
' 2>/dev/null || true)"
if [[ ! "$READY" =~ ^(0|[1-9][0-9]*)$ ]]; then
  log "peek_failed" '{}'
  silent "worker peek unreachable or invalid" '{}'
  exit 0
fi

STATE_DIR="$HOME/hooks/state"
STATE="$STATE_DIR/telegram-queue-$BRIDGE_NAME.json"
LAST_WAKE="$(jq -er '.last_wake_at | select(type == "number") | tostring' "$STATE" 2>/dev/null || true)"
[[ "$LAST_WAKE" =~ ^(0|[1-9][0-9]{0,14})$ ]] || LAST_WAKE=0
NOW="$(date +%s)"
if (( READY == 0 || (NOW >= LAST_WAKE && NOW - LAST_WAKE < 15) )); then
  silent "no ready work outside the cooldown" "$PEEK"
  exit 0
fi

# Pending work stays eligible after the cooldown, even if no new message
# arrived. Queue claims, not this timer, prevent overlapping work per chat.
if [[ "${HATCH_HOOK_DRY_RUN:-0}" != 1 ]]; then
  if mkdir -p "$STATE_DIR" &&
       printf '{"last_wake_at":%s}\n' "$NOW" > "$STATE.tmp.$$" &&
       mv "$STATE.tmp.$$" "$STATE"; then
    :
  else
    log "state_write_failed" '{}'
  fi
fi
log "wake" "$PEEK"
wake "telegram_queue_ready" "$PEEK"
