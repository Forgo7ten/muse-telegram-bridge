#!/usr/bin/env bash
# telegram-queue.sh — Muse hook polling script (detector)
#
# Purpose
#   Poll the Cloudflare Worker's counts-only GET /peek endpoint and
#   decide whether Muse should wake an agent turn to process queued
#   Telegram messages. This script is the "doorbell": it runs under
#   Muse's hook runtime (outside the agent VM lifecycle), holds no
#   credentials, and never reads message content.
#
# Install
#   cp hook/telegram-queue.sh ~/hooks/scripts/telegram-queue.sh
#   chmod 755 ~/hooks/scripts/telegram-queue.sh
#   Then register it (see hook/README.md and hook/registration.json):
#     hooks.add  id=telegram-queue
#                script_path=~/hooks/scripts/telegram-queue.sh
#                poll_interval_secs=5
#                prompt=<contents of hook/hook-prompt.md>
#   A new hook starts disabled. Run hooks.dry_run first (expect
#   "silent" before deployment, "wake" when messages are queued),
#   then hooks.enable.
#
# Contract (Muse hook runtime)
#   - `source "$HATCH_HOOK_RUNTIME"` provides log/silent/wake.
#   - Every run ends with exactly one silent/wake decision, even on
#     network errors or malformed data (fail-silent, never crash).
#   - The detector runs WITHOUT secrets or connector credentials,
#     which is why /peek returns counts only.
#   - State lives in ~/hooks/state/; dry runs (HATCH_HOOK_DRY_RUN=1)
#     must not write state.
#
# Wake logic
#   - New messages (max_update_id advanced)  -> wake, 15s cooldown
#     batches bursts so a busy turn is not re-spawned every 5s.
#   - Bus tasks pending for this bot, or finished bus tasks awaiting
#     this bot's report to the user           -> wake (same cooldown).
#     cc copies (non-primary mentions) never wake on their own.
#   - Pending rows but no wake for 600s      -> wake (stale retry:
#     a previous turn may have died before claiming).
#   - Rows stuck in processing past lease    -> wake after 120s
#     (stale claim: the owning turn likely died mid-work).
#   - Anything inconclusive                  -> silent.
#
# Multi-bridge (see docs/multi-bridge.md)
#   TELEGRAM_BRIDGE_CONFIG  per-bridge config path
#   TELEGRAM_BRIDGE_NAME    short name; selects the state file
# Register one hook per bridge, each with its own env values.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

CONFIG="${TELEGRAM_BRIDGE_CONFIG:-$HOME/workspace/muse-telegram-bridge/tools/config.json}"
BRIDGE_NAME="${TELEGRAM_BRIDGE_NAME:-default}"
BASE="$(jq -r '.worker_base_url // empty' "$CONFIG" 2>/dev/null || true)"
STATE_DIR="$HOME/hooks/state"
STATE="$STATE_DIR/telegram-queue-$BRIDGE_NAME.json"
mkdir -p "$STATE_DIR"

if [ -z "$BASE" ]; then
  log "config_missing" '{}'
  silent "bridge base url not configured" '{}'
  exit 0
fi

PEEK="$(curl --fail --silent --max-time 4 "$BASE/peek" 2>/dev/null || true)"
# A non-JSON or ok!=true body is inconclusive: stay silent, never crash
# out without a terminal decision.
if [ -z "$PEEK" ] || ! printf '%s' "$PEEK" | jq -e '.ok == true' >/dev/null 2>&1; then
  log "peek_failed" '{}'
  silent "worker peek unreachable or invalid" '{}'
  exit 0
fi

# Multi-bot task bus: wake for tasks dispatched to this bot and for
# finished tasks this bot must report. Bus failure is non-fatal.
BUS="$(curl --fail --silent --max-time 4 "$BASE/bus-peek" 2>/dev/null || true)"
if [ -z "$BUS" ] || ! printf '%s' "$BUS" | jq -e '.ok == true' >/dev/null 2>&1; then
  BUS='{"ok":true,"pending_tasks":0,"stale_tasks":0,"done_unreported":0,"max_task_id":0}'
fi
BUS_PENDING="$(printf '%s' "$BUS" | jq -r '.pending_tasks // 0' 2>/dev/null || echo 0)"
BUS_DONE="$(printf '%s' "$BUS" | jq -r '.done_unreported // 0' 2>/dev/null || echo 0)"
BUS_STALE="$(printf '%s' "$BUS" | jq -r '.stale_tasks // 0' 2>/dev/null || echo 0)"
BUS_MAXID="$(printf '%s' "$BUS" | jq -r '.max_task_id // 0' 2>/dev/null || echo 0)"
PEEK="$(printf '%s' "$PEEK" | jq -c --argjson bus "$BUS" '. + {bus: $bus}' 2>/dev/null || printf '%s' "$PEEK")"

PENDING="$(printf '%s' "$PEEK" | jq -r '.pending // 0' 2>/dev/null || echo 0)"
STALE="$(printf '%s' "$PEEK" | jq -r '.stale_processing // 0' 2>/dev/null || echo 0)"
MAXID="$(printf '%s' "$PEEK" | jq -r '.max_update_id // 0' 2>/dev/null || echo 0)"
LAST_WAKED=0
LAST_WAKE_AT=0
if [ -f "$STATE" ]; then
  LAST_WAKED="$(jq -r '.last_waked_max // 0' "$STATE" 2>/dev/null || echo 0)"
  LAST_WAKE_AT="$(jq -r '.last_wake_at // 0' "$STATE" 2>/dev/null || echo 0)"
fi
NOW="$(date +%s)"

REASON=""
if [ "$MAXID" -gt "$LAST_WAKED" ] && [ $((NOW - LAST_WAKE_AT)) -ge 15 ]; then
  REASON="telegram_queue_new_messages"
elif [ "$BUS_PENDING" -gt 0 ] && [ $((NOW - LAST_WAKE_AT)) -ge 15 ]; then
  REASON="telegram_bus_task"
elif [ "$BUS_DONE" -gt 0 ] && [ $((NOW - LAST_WAKE_AT)) -ge 15 ]; then
  REASON="telegram_bus_report"
elif [ "$PENDING" -gt 0 ] && [ $((NOW - LAST_WAKE_AT)) -ge 600 ]; then
  REASON="telegram_queue_stale_retry"
elif [ "$STALE" -gt 0 ] && [ $((NOW - LAST_WAKE_AT)) -ge 120 ]; then
  REASON="telegram_queue_stale_claim"
elif [ "$BUS_STALE" -gt 0 ] && [ $((NOW - LAST_WAKE_AT)) -ge 120 ]; then
  REASON="telegram_bus_stale_task"
fi

if [ -n "$REASON" ]; then
  if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
    TMP_STATE="$STATE.tmp.$$"
    printf '{"last_waked_max": %s, "last_wake_at": %s}\n' "$MAXID" "$NOW" > "$TMP_STATE"
    mv "$TMP_STATE" "$STATE"
  fi
  log "wake" "$PEEK"
  wake "$REASON" "$PEEK"
else
  silent "no new telegram queue messages" "$PEEK"
fi
