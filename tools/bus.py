#!/usr/bin/env python3
"""Multi-bot task bus: dispatch work between bridge bots and collect reports.

Telegram never delivers one bot's messages to another bot, so bots
cannot coordinate through group messages. Instead the primary bot's
agent creates tasks here; the target bot's hook wakes its agent via
the bus counts merged into the gateway's /peek; the target executes,
posts progress in the group as itself, and completes the task with a
result; the primary bot then reports the collected results to the
user.

Every dispatch must carry the ORIGINAL sender as --origin-user-id /
--origin-role (owner|member|bot): the worker scopes its permissions
by origin_role, not by which bot dispatched. A member-origin task
stays member-scoped even when an owner-tier bot relays it; a task
with no origin is treated as lowest privilege by the worker.

On the VPS route every bot shares the gateway's single database, so
bus claims always arbitrate across bots and Muses. The gateway
enforces ownership: a client can only create tasks from its own bots
and claim/complete tasks addressed to its own bots.

Commands:
  bus.py create --from-bot <id> --to-bot <id> --chat-id <id> [--reply-to <msg_id>]
                --origin-user-id <id> --origin-role owner|member|bot --task "..."
  bus.py claim --bot-id <id> [--limit <n>]
                Claimed rows carry origin_user_id / origin_role.
  bus.py touch --task-id <id> --claim-token <t>
                Refresh the 10-minute task lease during long work.
  bus.py complete --task-id <id> --claim-token <t> --result "..."
  bus.py fail --task-id <id> --claim-token <t> [--error "..."]
  bus.py list --bot-id <id> [--as assigner|worker|both] [--unreported] [--limit <n>]
  bus.py ack-report --task-id <id>
  bus.py stats --bot-id <id>
  bus.py peers
                List reachable bots (bot_id + username) on this gateway.
  bus.py claim-orchestration --chat-id <id> --message-id <id> --bot-id <id>
  bus.py claim-task --task-id <id> --bot-id <id>
All commands print one JSON object; exit code 0 only when ok:true.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_api

load_cfg = gateway_api.load_cfg


def _body(**items):
    return {k: v for k, v in items.items() if v is not None}


def claim(cfg, bot_id, limit):
    return gateway_api.request(cfg, "POST", "/api/bus/claim",
                               {"bot_id": bot_id, "limit": int(limit)})


def claim_orchestration(cfg, chat_id, message_id, bot_id):
    return gateway_api.request(cfg, "POST", "/api/bus/claim-orchestration", {
        "chat_id": chat_id, "message_id": message_id, "bot_id": bot_id})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Multi-bot task bus helper (VPS gateway)")
    ap.add_argument("--config", help="bridge config path (multi-bridge)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create")
    p.add_argument("--from-bot", type=int, required=True)
    p.add_argument("--to-bot", type=int, required=True)
    p.add_argument("--chat-id", type=int)
    p.add_argument("--reply-to", type=int)
    p.add_argument("--origin-user-id", type=int,
                   help="numeric user_id of the original sender")
    p.add_argument("--origin-role", choices=["owner", "member", "bot"],
                   help="trust tier of the original sender; the worker "
                        "scopes permissions by this, not by the dispatcher")
    p.add_argument("--task", required=True)
    p = sub.add_parser("claim"); p.add_argument("--bot-id", type=int, required=True)
    p.add_argument("--limit", type=int, default=5)
    p = sub.add_parser("touch")
    p.add_argument("--task-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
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
    p.add_argument("--unreported", action="store_true",
                   help="only active or finished-but-unreported tasks")
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("ack-report"); p.add_argument("--task-id", type=int, required=True)
    p = sub.add_parser("stats"); p.add_argument("--bot-id", type=int, required=True)
    sub.add_parser("peers")
    p = sub.add_parser("claim-orchestration")
    p.add_argument("--chat-id", type=int, required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--bot-id", type=int, required=True)
    p = sub.add_parser("claim-task")
    p.add_argument("--task-id", type=int, required=True)
    p.add_argument("--bot-id", type=int, required=True)
    args = ap.parse_args(argv)

    cfg = load_cfg(args.config)

    if args.cmd == "create":
        result = gateway_api.request(cfg, "POST", "/api/bus/create", _body(
            from_bot=args.from_bot, to_bot=args.to_bot, chat_id=args.chat_id,
            reply_to=args.reply_to, task=args.task,
            origin_user_id=args.origin_user_id,
            origin_role=args.origin_role))
    elif args.cmd == "claim":
        result = claim(cfg, args.bot_id, args.limit)
    elif args.cmd == "touch":
        result = gateway_api.request(cfg, "POST", "/api/bus/touch", {
            "task_id": args.task_id, "claim_token": args.claim_token})
    elif args.cmd == "complete":
        result = gateway_api.request(cfg, "POST", "/api/bus/complete", {
            "task_id": args.task_id, "claim_token": args.claim_token,
            "result": args.result})
    elif args.cmd == "fail":
        result = gateway_api.request(cfg, "POST", "/api/bus/fail", {
            "task_id": args.task_id, "claim_token": args.claim_token,
            "error": args.error})
    elif args.cmd == "list":
        body = {"bot_id": args.bot_id, "as": args.as_who, "limit": args.limit}
        if args.unreported:
            body["unreported_only"] = True
        result = gateway_api.request(cfg, "POST", "/api/bus/list", body)
    elif args.cmd == "ack-report":
        result = gateway_api.request(cfg, "POST", "/api/bus/ack-report",
                                     {"task_id": args.task_id})
    elif args.cmd == "claim-orchestration":
        result = claim_orchestration(cfg, args.chat_id, args.message_id,
                                     args.bot_id)
    elif args.cmd == "claim-task":
        result = gateway_api.request(cfg, "POST", "/api/bus/claim-task", {
            "task_id": args.task_id, "bot_id": args.bot_id})
    elif args.cmd == "stats":
        result = gateway_api.request(cfg, "POST", "/api/bus/stats",
                                     {"bot_id": args.bot_id})
    elif args.cmd == "peers":
        result = gateway_api.request(cfg, "GET", "/api/bus/peers")
    else:
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
