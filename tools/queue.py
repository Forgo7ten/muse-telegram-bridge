#!/usr/bin/env python3
"""Queue helper for the Muse telegram bridge (agent side).

Talks to the VPS gateway (src/muse_telegram_gateway) over its authenticated HTTP
API via tools/gateway_api.py. Config (non-secret ids) lives in
config.json next to this file; the client token comes from
TELEGRAM_BRIDGE_CLIENT_TOKEN or client_token_file (see docs/vps.md).

Commands:
  queue.py claim [--limit 10] [--bot-id N]
                                  Claim pending (or stale-processing) rows.
                                  Prints {"ok":true,"claim_token":"...","rows":[...]}
                                  Each row: seq, bot_id, update_id, chat_id,
                                  chat_type, user_id, ack_message_id,
                                  ack_pending, attempts, update (raw
                                  Telegram update object). ack_pending is
                                  true while the gateway's ack ("收到，正在
                                  处理…") send is still in flight: then
                                  ack_message_id may still be null - do not
                                  send a duplicate ack; if ack_message_id
                                  is present, edit that message as the
                                  status/final reply instead.
  queue.py touch --claim-token T --bot-id N [--update-id N]
                                  Refresh the claim lease (call before long
                                  work so the row is not reclaimed mid-task).
  queue.py done --update-id N --claim-token T --bot-id N [--reply-message-id M]
  queue.py fail --update-id N --claim-token T --bot-id N --error "..."
                                  Back to pending, or 'failed' after 3 attempts.
  queue.py stats                  Counts by status (this client only).
  queue.py allowlist list|add|remove --bot-id N ...
                                  Whitelist maintenance for one of this
                                  client's bots.
  queue.py cleanup [--days 7]     Delete done rows older than N days and
                                  failed rows older than 30 days.

Claim uses a per-batch claim_token so two agent turns can never process
the same row; done/fail require the token and report ok:false when the
token no longer owns the row. --bot-id is required wherever
update_id needs disambiguation (it is only unique per bot); claim's
--bot-id is an optional filter and defaults to this bridge's bot_id
from config.json.

Exit code is 0 only when the printed JSON has ok:true.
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


def claim(cfg, limit, bot_id=None):
    return gateway_api.request(cfg, "POST", "/api/claim",
                               _body(limit=int(limit), bot_id=bot_id))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Gateway telegram queue helper")
    ap.add_argument("--config", help="bridge config path (multi-bridge; "
                    "default: TELEGRAM_BRIDGE_CONFIG env or tools/config.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("claim"); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--bot-id", type=int)
    p = sub.add_parser("touch")
    p.add_argument("--claim-token", required=True)
    p.add_argument("--update-id", type=int)
    p.add_argument("--bot-id", type=int, required=True)
    p = sub.add_parser("done")
    p.add_argument("--update-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--bot-id", type=int, required=True)
    p.add_argument("--reply-message-id", type=int)
    p = sub.add_parser("fail")
    p.add_argument("--update-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--bot-id", type=int, required=True)
    p.add_argument("--error", default="")
    sub.add_parser("stats")
    p = sub.add_parser("allowlist", help="whitelist maintenance")
    asub = p.add_subparsers(dest="acmd", required=True)
    pl = asub.add_parser("list"); pl.add_argument("--bot-id", type=int, required=True)
    pa = asub.add_parser("add"); pa.add_argument("--user-id", type=int, required=True)
    pa.add_argument("--bot-id", type=int, required=True)
    pa.add_argument("--role", choices=["owner", "member", "bot"], default="member")
    pa.add_argument("--note", default="")
    pr = asub.add_parser("remove"); pr.add_argument("--user-id", type=int, required=True)
    pr.add_argument("--bot-id", type=int, required=True)
    p = sub.add_parser("cleanup"); p.add_argument("--days", type=int, default=7)
    args = ap.parse_args(argv)

    cfg = load_cfg(args.config)
    # Default the bot filter to this bridge's own bot when configured,
    # so a multi-bot client never claims a sibling bot's rows by accident.
    own_bot = cfg.get("bot_id")

    if args.cmd == "claim":
        bot_id = args.bot_id if args.bot_id is not None else own_bot
        result = claim(cfg, args.limit, bot_id)
    elif args.cmd == "touch":
        result = gateway_api.request(cfg, "POST", "/api/touch", _body(
            claim_token=args.claim_token, update_id=args.update_id,
            bot_id=args.bot_id))
    elif args.cmd == "done":
        result = gateway_api.request(cfg, "POST", "/api/done", _body(
            update_id=args.update_id, claim_token=args.claim_token,
            bot_id=args.bot_id,
            reply_message_id=args.reply_message_id))
    elif args.cmd == "fail":
        result = gateway_api.request(cfg, "POST", "/api/fail", _body(
            update_id=args.update_id, claim_token=args.claim_token,
            bot_id=args.bot_id, error=args.error))
    elif args.cmd == "allowlist":
        bot_id = args.bot_id
        if args.acmd == "list":
            path = f"/api/allowlist?bot_id={bot_id}"
            result = gateway_api.request(cfg, "GET", path)
        elif args.acmd == "add":
            result = gateway_api.request(cfg, "POST", "/api/allowlist", _body(
                bot_id=bot_id, user_id=args.user_id, role=args.role,
                note=args.note))
        else:
            result = gateway_api.request(cfg, "POST", "/api/allowlist/remove",
                                         _body(bot_id=bot_id,
                                               user_id=args.user_id))
    elif args.cmd == "stats":
        result = gateway_api.request(cfg, "GET", "/api/stats")
    elif args.cmd == "cleanup":
        result = gateway_api.request(cfg, "POST", "/api/cleanup",
                                     {"days": args.days})
    else:
        return 2

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
