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
                                  user_id, ack_message_id, attempts, payload(JSON string).
  queue.py touch --claim-token T [--update-id N]
                                  Refresh the claim lease (call before long
                                  work so the row is not reclaimed mid-task).
  queue.py done --update-id N --claim-token T [--reply-message-id M]
  queue.py fail --update-id N --claim-token T --error "..."
                                  Back to pending, or 'failed' after 3 attempts.
  queue.py stats                  Counts by status.
  queue.py cleanup [--days 7]     Delete done rows older than N days and
                                  failed rows older than 30 days.

Claim uses a per-batch claim_token so two agent turns can never process
the same row: only rows stamped with this batch's token are returned,
and done/fail require the token. done/fail report ok:false when the
token no longer owns the row (lease expired and it was reclaimed), so
the agent never mistakes a lost claim for a completed one.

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
    with open(path or CFG_PATH, encoding="utf-8") as fh:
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


def claim(cfg, limit):
    limit = max(1, min(int(limit), 50))
    token = uuid.uuid4().hex
    d1_query(cfg, (
        "UPDATE updates SET status='processing', claimed_at=unixepoch(),"
        " claim_token=?, attempts=attempts+1"
        " WHERE update_id IN ("
        "   SELECT update_id FROM updates"
        "   WHERE status='pending'"
        "      OR (status='processing' AND claimed_at < unixepoch() - ?)"
        "   ORDER BY update_id LIMIT ?)"
    ), [token, STALE_SECS, limit])
    got = d1_query(cfg, (
        "SELECT update_id, chat_id, chat_type, user_id, ack_message_id,"
        " attempts, payload FROM updates WHERE claim_token=? ORDER BY update_id"
    ), [token])
    return {"ok": True, "claim_token": token, "rows": got.get("results", [])}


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
    pa = asub.add_parser("add"); pa.add_argument("--user-id", type=int, required=True)
    pa.add_argument("--role", choices=["owner", "member", "bot"], default="member")
    pa.add_argument("--note", default="")
    pr = asub.add_parser("remove"); pr.add_argument("--user-id", type=int, required=True)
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
            ), [args.user_id, args.role, args.note])
            result = {"ok": True, "user_id": args.user_id, "role": args.role}
        else:
            got = d1_query(cfg, "DELETE FROM allowlist WHERE user_id=?", [args.user_id])
            changed = changes_of(got)
            result = {"ok": bool(changed), "removed": changed or 0}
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
