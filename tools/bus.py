#!/usr/bin/env python3
"""Multi-bot task bus: dispatch work between bridge bots and collect reports.

Telegram never delivers one bot's messages to another bot, so bots
cannot coordinate through group messages. Instead the primary bot's
agent creates tasks here; the target bot's hook wakes its agent via
the Worker's /bus-peek counts; the target executes, posts progress in
the group as itself, and completes the task with a result; the
primary bot then reports the collected results to the user.

The bus table lives in the bridge D1 by default, or in a shared
BUS_DB (config bus_d1_id) when several bridges coordinate.

Commands:
  bus.py create --from-bot <id> --to-bot <id> --chat-id <id> [--reply-to <msg_id>] --task "..."
  bus.py claim --bot-id <id> [--limit <n>]
  bus.py complete --task-id <id> --claim-token <t> --result "..."
  bus.py fail --task-id <id> --claim-token <t> [--error "..."]
  bus.py list --bot-id <id> [--as assigner|worker|both]
  bus.py ack-report --task-id <id>
  bus.py stats --bot-id <id>
  bus.py claim-orchestration --chat-id <id> --message-id <id> --bot-id <id>
  bus.py claim-task --task-id <id> --bot-id <id>
All commands print one JSON object.
"""
import argparse
import json
import os
import re
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cf_api

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.environ.get("TELEGRAM_BRIDGE_CONFIG") or os.path.join(HERE, "config.json")
STALE_SECS = 600
MAX_ATTEMPTS = 3

CLAIM_SQL = (
    "UPDATE bot_tasks SET status='processing', claimed_at=unixepoch(),"
    " claim_token=?, attempts=attempts+1"
    " WHERE id IN ("
    "   SELECT id FROM bot_tasks"
    "   WHERE to_bot=? AND (status='pending'"
    "      OR (status='processing' AND claimed_at < unixepoch() - ?))"
    "   ORDER BY id LIMIT ?)"
)


def load_cfg(path=None):
    with open(path or CFG_PATH, encoding="utf-8") as fh:
        cfg = json.load(fh)
    d1_id = str(cfg.get("bus_d1_id") or cfg.get("d1_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", d1_id):
        raise SystemExit("config.json: bus_d1_id/d1_id missing or malformed")
    cfg["_bus_shared"] = is_shared_bus(cfg)
    cfg["bus_d1_id"] = d1_id
    return cfg


def is_shared_bus(cfg):
    """True when the bus lives in a dedicated shared D1 (deploy
    --bus-d1-name), so claims arbitrate across bots/Muses. When the bus
    falls back to this bridge's own queue D1, a claim is only a local
    record and cannot stop another Muse from also acting."""
    bus_id = str(cfg.get("bus_d1_id") or "")
    own_id = str(cfg.get("d1_id") or "")
    return bool(bus_id) and bool(own_id) and bus_id != own_id


def claim_orchestration(cfg, chat_id, message_id, bot_id):
    got = d1_query(cfg, (
        "INSERT OR IGNORE INTO bot_claims (chat_id, message_id, bot_id, claimed_at)"
        " VALUES (?, ?, ?, unixepoch())"
    ), [chat_id, message_id, bot_id])
    shared = bool(cfg.get("_bus_shared", is_shared_bus(cfg)))
    if changes_of(got) == 1:
        result = {"ok": True, "primary": True, "holder_bot_id": bot_id, "shared": shared}
    else:
        holder = d1_query(cfg, (
            "SELECT bot_id FROM bot_claims WHERE chat_id=? AND message_id=?"
        ), [chat_id, message_id])
        rows = holder.get("results") or [{}]
        result = {"ok": True, "primary": False, "holder_bot_id": rows[0].get("bot_id"),
                  "shared": shared}
    if not shared:
        result["note"] = ("bus_not_shared: this claim only arbitrates within this "
                          "bridge; across Muses rely on semantic addressee judgement")
    return result


def d1_query(cfg, sql, params=None):
    account_id = cfg.get("bus_account_id") or cfg.get("account_id") or cf_api.env_account_id()
    return cf_api.d1_query(account_id, cfg["bus_d1_id"], sql, params)


def changes_of(result):
    meta = result.get("meta") or {}
    changes = meta.get("changes")
    return changes if isinstance(changes, int) else None


def claim(cfg, bot_id, limit):
    limit = max(1, min(int(limit), 20))
    token = secrets.token_hex(16)
    d1_query(cfg, CLAIM_SQL, [token, bot_id, STALE_SECS, limit])
    got = d1_query(cfg, (
        "SELECT id, from_bot, to_bot, chat_id, reply_to, task, attempts, created_at"
        " FROM bot_tasks WHERE claim_token=? ORDER BY id"
    ), [token])
    return {"ok": True, "claim_token": token, "tasks": got.get("results", [])}


def main():
    ap = argparse.ArgumentParser(description="Multi-bot task bus helper")
    ap.add_argument("--config", help="bridge config path (multi-bridge)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create")
    p.add_argument("--from-bot", type=int, required=True)
    p.add_argument("--to-bot", type=int, required=True)
    p.add_argument("--chat-id", type=int)
    p.add_argument("--reply-to", type=int)
    p.add_argument("--task", required=True)
    p = sub.add_parser("claim"); p.add_argument("--bot-id", type=int, required=True)
    p.add_argument("--limit", type=int, default=5)
    p = sub.add_parser("complete")
    p.add_argument("--task-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--result", required=True)
    p = sub.add_parser("fail")
    p.add_argument("--task-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--error", default="")
    p = sub.add_parser("list"); p.add_argument("--bot-id", type=int, required=True)
    p.add_argument("--as", dest="as_who", choices=["assigner", "worker", "both"], default="both")
    p = sub.add_parser("ack-report"); p.add_argument("--task-id", type=int, required=True)
    p = sub.add_parser("stats"); p.add_argument("--bot-id", type=int, required=True)
    p = sub.add_parser("claim-orchestration")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--bot-id", type=int, required=True)
    p = sub.add_parser("claim-task")
    p.add_argument("--task-id", type=int, required=True)
    p.add_argument("--bot-id", type=int, required=True)
    args = ap.parse_args()

    cfg = load_cfg(args.config)

    if args.cmd == "create":
        got = d1_query(cfg, (
            "INSERT INTO bot_tasks (from_bot, to_bot, chat_id, reply_to, task, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', unixepoch())"
        ), [args.from_bot, args.to_bot, args.chat_id, args.reply_to, args.task])
        meta = got.get("meta") or {}
        result = {"ok": True, "task_id": meta.get("last_row_id"), "to_bot": args.to_bot}
    elif args.cmd == "claim":
        result = claim(cfg, args.bot_id, args.limit)
    elif args.cmd == "complete":
        got = d1_query(cfg, (
            "UPDATE bot_tasks SET status='done', result=?, done_at=unixepoch()"
            " WHERE id=? AND claim_token=? AND status='processing'"
        ), [args.result, args.task_id, args.claim_token])
        changed = changes_of(got)
        result = {"ok": changed == 1}
        if not result["ok"]:
            result["error"] = "claim_lost_or_task_missing"
    elif args.cmd == "fail":
        got = d1_query(cfg, (
            "UPDATE bot_tasks SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,"
            " result=?, claim_token=NULL WHERE id=? AND claim_token=?"
        ), [MAX_ATTEMPTS, args.error, args.task_id, args.claim_token])
        changed = changes_of(got)
        result = {"ok": changed == 1}
        if not result["ok"]:
            result["error"] = "claim_lost_or_task_missing"
    elif args.cmd == "list":
        if args.as_who == "assigner":
            where, params = "from_bot=?", [args.bot_id]
        elif args.as_who == "worker":
            where, params = "to_bot=?", [args.bot_id]
        else:
            where, params = "(from_bot=? OR to_bot=?)", [args.bot_id, args.bot_id]
        got = d1_query(cfg, (
            "SELECT id, from_bot, to_bot, chat_id, reply_to, task, status, result,"
            f" attempts, created_at, done_at, reported_at FROM bot_tasks WHERE {where}"
            " ORDER BY id DESC LIMIT 50"
        ), params)
        result = {"ok": True, "tasks": got.get("results", [])}
    elif args.cmd == "ack-report":
        got = d1_query(cfg, (
            "UPDATE bot_tasks SET reported_at=unixepoch() WHERE id=? AND status='done'"
        ), [args.task_id])
        changed = changes_of(got)
        result = {"ok": changed == 1}
    elif args.cmd == "claim-orchestration":
        result = claim_orchestration(cfg, args.chat_id, args.message_id, args.bot_id)
    elif args.cmd == "claim-task":
        token = secrets.token_hex(16)
        got = d1_query(cfg, (
            "UPDATE bot_tasks SET status='processing', claimed_at=unixepoch(),"
            " claim_token=?, attempts=attempts+1"
            " WHERE id=? AND to_bot=? AND (status='pending'"
            "   OR (status='processing' AND claimed_at < unixepoch() - ?))"
        ), [token, args.task_id, args.bot_id, STALE_SECS])
        if changes_of(got) == 1:
            row = d1_query(cfg, (
                "SELECT id, from_bot, to_bot, chat_id, reply_to, task, attempts"
                " FROM bot_tasks WHERE id=?"
            ), [args.task_id])
            result = {"ok": True, "claim_token": token, "task": (row.get("results") or [None])[0]}
        else:
            result = {"ok": False, "error": "task_not_claimable"}
    elif args.cmd == "stats":
        got = d1_query(cfg, (
            "SELECT"
            " SUM(CASE WHEN to_bot=? AND status='pending' THEN 1 ELSE 0 END) AS pending_tasks,"
            " SUM(CASE WHEN to_bot=? AND status='processing' THEN 1 ELSE 0 END) AS processing_tasks,"
            " SUM(CASE WHEN from_bot=? AND status='done' AND reported_at IS NULL THEN 1 ELSE 0 END) AS done_unreported,"
            " SUM(CASE WHEN from_bot=? AND status IN ('pending','processing') THEN 1 ELSE 0 END) AS outstanding"
            " FROM bot_tasks"
        ), [args.bot_id, args.bot_id, args.bot_id, args.bot_id])
        rows = got.get("results") or [{}]
        result = {"ok": True, **{k: (v or 0) for k, v in rows[0].items()}}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
