#!/usr/bin/env python3
"""D1 queue helper for the Muse telegram bridge (agent side).

Talks to Cloudflare D1 via tools/cf_api.py: the Muse Cloudflare
connector by default, or direct mode with a self-managed API token
(CF_API_TOKEN / CF_VIA_VAULT; see docs/self-managed.md). Config
(non-secret ids) lives in config.json next to this file:
{"d1_id": "...", "account_id": "..." (optional), ...}.

Commands:
  queue.py claim [--limit 10]     Claim pending (or stale-processing) rows.
                                  Prints {"ok":true,"claim_token":"...","rows":[...]}
                                  Each row: update_id, chat_id, chat_type,
                                  user_id, attempts, and normalized input.
  queue.py touch --claim-token T [--update-id N]
                                  Refresh the claim lease (call before long
                                  work so the row is not reclaimed mid-task).
  queue.py done --update-id N --claim-token T [--reply-message-id M]
  queue.py fail --update-id N --claim-token T --error "..."
                                  Back to pending, or 'failed' after 3 attempts.
  queue.py stats                  Counts by status.
  queue.py cleanup [--days 7]     Delete done rows older than N days and
                                  failed rows older than 30 days.

A batch can claim one row per chat. A valid lease excludes other turns
from that chat; recovery may retry after lease expiry. Roles are checked
against D1 when the row is returned, not from deploy-time configuration.

Exit code is 0 only when the printed JSON has ok:true.
"""
import argparse
import json
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cf_api

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.environ.get("TELEGRAM_BRIDGE_CONFIG") or os.path.join(HERE, "config.json")
STALE_SECS = 600
MAX_ATTEMPTS = 3


def load_cfg(path=None):
    with open(os.path.expanduser(path or CFG_PATH), encoding="utf-8") as fh:
        cfg = json.load(fh)
    d1_id = str(cfg.get("d1_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", d1_id):
        raise SystemExit("config.json: d1_id missing or malformed")
    cfg["d1_id"] = d1_id
    return cfg


find_query_result = cf_api.find_query_result


def d1_query(cfg, sql, params=None):
    """Run one D1 statement. Returns {success, results, meta}."""
    account_id = cfg.get("account_id") or cf_api.env_account_id()
    return cf_api.d1_query(account_id, cfg["d1_id"], sql, params)


def changes_of(result):
    meta = result.get("meta") or {}
    changes = meta.get("changes")
    return changes if isinstance(changes, int) else None


def admit_claim(row, cfg):
    """Normalize one row without handing rejected message text to the agent."""
    raw = row.pop("payload", "")
    current_role = row.pop("current_role", None)
    kind = row.pop("kind")
    sender_role = row.pop("sender_role")
    ignored = {"kind": "ignored", "reason": "unsupported_or_no_longer_authorized"}
    try:
        update = json.loads(raw)
        callback = update.get("callback_query")
        message = update.get("message") or update.get("edited_message") or {}
        sender = (callback or message).get("from") or {}
        if sender.get("id") != row["user_id"]:
            return ignored
        if kind == "callback":
            if callback and sender.get("is_bot") is False and current_role == "owner":
                return {"kind": "callback", "role": "owner", "payload": update}
            return ignored
        if message.get("sender_chat"):
            return ignored
        if kind == "partner_task":
            if (current_role != "bot" or sender.get("is_bot") is not True
                    or not update.get("message") or message.get("forward_origin")):
                return ignored
            reply_sender = (message.get("reply_to_message") or {}).get("from") or {}
            if reply_sender.get("is_bot") is True:
                return ignored
            chat = message.get("chat") or {}
            match = re.fullmatch(r"/task@([a-z0-9_]+)[ \t\r\n]+([\s\S]+)",
                                 message.get("text", ""), flags=re.IGNORECASE | re.ASCII)
            if (chat.get("type") not in ("group", "supergroup")
                    or chat.get("id") != row["chat_id"]
                    or not match or match[1].lower() != str(cfg.get("bot_username", "")).lower()
                    or not match[2].strip()):
                return ignored
            source_message_id = message.get("message_id")
            if type(source_message_id) is not int or source_message_id <= 0:
                return ignored
            return {"kind": "partner_task", "role": "bot", "text": match[2].strip(),
                    "message_id": source_message_id,
                    "message_thread_id": message.get("message_thread_id")}
        if kind != "human" or sender.get("is_bot") is not False or current_role not in ("owner", "member"):
            return ignored
        # A promotion after enqueueing should not grant an earlier member
        # message the new owner's authority; a downgrade applies immediately.
        role = "member" if sender_role == "member" else current_role
        return {"kind": "human", "role": role, "payload": update}
    except (ValueError, AttributeError, KeyError, TypeError):
        return ignored


EXPIRE_SQL = """
UPDATE updates SET status='failed', claim_token=NULL,
  error='lease expired after maximum attempts', done_at=unixepoch()
WHERE attempts >= ? AND
  (status='pending' OR
   (status='processing' AND COALESCE(claimed_at, 0) < unixepoch() - ?))
"""

CLAIM_SQL = """
UPDATE updates SET status='processing', claimed_at=unixepoch(),
    claim_token=?, attempts=attempts+1
WHERE update_id IN (
  SELECT u.update_id FROM updates AS u
  WHERE u.attempts < ? AND
    (u.status='pending' OR (u.status='processing' AND COALESCE(u.claimed_at, 0) < unixepoch() - ?))
    AND NOT EXISTS (
      SELECT 1 FROM updates AS other
      WHERE other.chat_id IS u.chat_id AND other.update_id <> u.update_id
        AND other.status IN ('pending', 'processing')
        AND (other.update_id < u.update_id OR
             (other.status='processing' AND COALESCE(other.claimed_at, 0) >= unixepoch() - ?))
    )
  ORDER BY u.update_id LIMIT ?
)
"""


def claim(cfg, limit):
    limit = max(1, min(int(limit), 50))
    token = uuid.uuid4().hex
    d1_query(cfg, EXPIRE_SQL, [MAX_ATTEMPTS, STALE_SECS])
    d1_query(cfg, CLAIM_SQL, [token, MAX_ATTEMPTS, STALE_SECS, STALE_SECS, limit])
    got = d1_query(cfg, (
        "SELECT u.update_id, u.chat_id, u.chat_type, u.user_id, u.kind, u.sender_role,"
        " u.attempts, u.payload, a.role AS current_role FROM updates AS u"
        " LEFT JOIN allowlist a ON a.user_id=u.user_id"
        " WHERE u.claim_token=? AND u.status='processing' ORDER BY u.update_id"
    ), [token])
    rows = got.get("results", [])
    for row in rows:
        row["input"] = admit_claim(row, cfg)
    return {"ok": True, "claim_token": token, "rows": rows}


def positive_id(value):
    parsed = int(value)
    if not 0 < parsed < 2**52:
        raise argparse.ArgumentTypeError("expected a positive Telegram user/bot id")
    return parsed


def main():
    ap = argparse.ArgumentParser(description="D1 telegram queue helper")
    ap.add_argument("--config", help="bridge config path (multi-bridge; "
                    "default: TELEGRAM_BRIDGE_CONFIG env or tools/config.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("claim"); p.add_argument("--limit", type=int, default=10)
    p = sub.add_parser("touch")
    p.add_argument("--claim-token", required=True)
    p.add_argument("--update-id", type=int)
    p = sub.add_parser("done")
    p.add_argument("--update-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--reply-message-id", type=int)
    p = sub.add_parser("fail")
    p.add_argument("--update-id", type=int, required=True)
    p.add_argument("--claim-token", required=True)
    p.add_argument("--error", default="")
    sub.add_parser("stats")
    p = sub.add_parser("allowlist", help="whitelist maintenance")
    asub = p.add_subparsers(dest="acmd", required=True)
    asub.add_parser("list")
    pa = asub.add_parser("add"); pa.add_argument("--user-id", type=positive_id, required=True)
    pa.add_argument("--role", choices=["owner", "member", "bot"], default="member")
    pa.add_argument("--note", default="")
    pr = asub.add_parser("remove"); pr.add_argument("--user-id", type=positive_id, required=True)
    p = sub.add_parser("cleanup"); p.add_argument("--days", type=int, default=7)
    args = ap.parse_args()

    cfg = load_cfg(args.config)

    if args.cmd == "claim":
        result = claim(cfg, args.limit)
    elif args.cmd == "touch":
        if args.update_id is not None:
            got = d1_query(cfg, (
                "UPDATE updates SET claimed_at=unixepoch()"
                " WHERE claim_token=? AND update_id=? AND status='processing'"
            ), [args.claim_token, args.update_id])
        else:
            got = d1_query(cfg, (
                "UPDATE updates SET claimed_at=unixepoch()"
                " WHERE claim_token=? AND status='processing'"
            ), [args.claim_token])
        changed = changes_of(got)
        result = {"ok": bool(changed), "touched": changed or 0}
        if not changed:
            result["error"] = "claim_lost"
    elif args.cmd == "done":
        got = d1_query(cfg, (
            "UPDATE updates SET status='done', done_at=unixepoch(),"
            " reply_message_id=?, error=NULL"
            " WHERE update_id=? AND claim_token=? AND status='processing'"
        ), [args.reply_message_id, args.update_id, args.claim_token])
        changed = changes_of(got)
        result = {"ok": changed == 1, "meta": got.get("meta", {})}
        if changed != 1:
            result["error"] = "claim_lost_or_row_missing"
    elif args.cmd == "fail":
        got = d1_query(cfg, (
            "UPDATE updates SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,"
            " claim_token=NULL, error=?"
            " WHERE update_id=? AND claim_token=? AND status='processing'"
        ), [MAX_ATTEMPTS, args.error[:500], args.update_id, args.claim_token])
        changed = changes_of(got)
        result = {"ok": changed == 1, "meta": got.get("meta", {})}
        if changed != 1:
            result["error"] = "claim_lost_or_row_missing"
    elif args.cmd == "allowlist":
        if args.acmd == "list":
            got = d1_query(cfg, "SELECT user_id, role, note, added_at FROM allowlist ORDER BY role, user_id")
            result = {"ok": True, "allowlist": got.get("results", [])}
        elif args.acmd == "add":
            got = d1_query(cfg, (
                "INSERT INTO allowlist (user_id, role, note, added_at) VALUES (?, ?, ?, unixepoch())"
                " ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, note=excluded.note"
                " WHERE allowlist.role<>'owner' OR excluded.role='owner'"
            ), [args.user_id, args.role, args.note[:500]])
            result = {"ok": changes_of(got) == 1, "user_id": args.user_id, "role": args.role}
            if not result["ok"]:
                result["error"] = "owner_cannot_be_demoted_by_add"
        else:
            got = d1_query(cfg, (
                "DELETE FROM allowlist WHERE user_id=? AND (role<>'owner' OR EXISTS ("
                " SELECT 1 FROM allowlist WHERE role='owner' AND user_id<>?))"
            ), [args.user_id, args.user_id])
            changed = changes_of(got)
            result = {"ok": changed == 1, "removed": changed or 0}
            if not result["ok"]:
                result["error"] = "not_found_or_last_owner"
    elif args.cmd == "stats":
        got = d1_query(cfg, "SELECT status, COUNT(*) AS n FROM updates GROUP BY status")
        result = {"ok": True, "stats": got.get("results", [])}
    elif args.cmd == "cleanup":
        days = max(1, min(int(args.days), 3650))
        got = d1_query(cfg, (
            "DELETE FROM updates WHERE status='done' AND done_at < unixepoch() - ?"
        ), [days * 86400])
        got_failed = d1_query(cfg, (
            "DELETE FROM updates WHERE status='failed'"
            " AND COALESCE(claimed_at, received_at) < unixepoch() - ?"
        ), [30 * 86400])
        result = {"ok": True, "meta": got.get("meta", {}), "failed_meta": got_failed.get("meta", {})}
    else:
        return 2

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
