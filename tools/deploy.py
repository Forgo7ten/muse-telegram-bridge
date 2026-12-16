#!/usr/bin/env python3
"""Deploy the telegram bridge to Cloudflare. Idempotent: safe to re-run.

Two access modes (see tools/cf_api.py): the Muse Cloudflare
connector (OAuth, default inside Muse), or direct mode with your own
scoped API token via CF_API_TOKEN / CF_ACCOUNT_ID environment
variables (self-managed; see docs/self-managed.md).

What it does:
  1. Lists Cloudflare accounts; picks --account-id, the config's
     account_id, or the only account. Refuses to guess among several.
  2. Reads the account workers.dev subdomain; if none exists and
     --workers-subdomain is given, tries to set it via API (if the API
     refuses, create it once in the dashboard: Workers & Pages).
  3. Creates the D1 database (or reuses one with the same name) and
     applies worker/schema.sql.
  4. Generates the webhook secret if missing (mode 600 file).
  5. Verifies the queue schema, seeds an empty D1 allowlist, and uploads
     the Worker with WEBHOOK_SECRET, DB and bot routing settings.
  6. Enables the workers.dev subdomain route for the script
     (POST .../scripts/<name>/subdomain {"enabled": true}) — new
     scripts default to disabled, without this the URL 404s.
  7. Writes tools/config.json and verifies /health and /peek.

Usage:
  deploy.py --bot-username <name> --bot-id <id> --owner-ids <id[,id...]>
            [--account-id <id>] [--workers-subdomain <name>]
            [--worker-name muse-telegram-worker] [--d1-name muse-telegram-queue]

After this: install the hook, then
  tg.py set-webhook --url <worker_base_url>/tg-webhook --secret-file <secret file>
"""
import argparse
import json
import os
import re
import secrets
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cf_api
from tg import WEBHOOK_UPDATES

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CFG_PATH = os.path.join(HERE, "config.json")
SECRET_PATH = os.path.join(ROOT, "webhook-secret.txt")
COMPATIBILITY_DATE = "2025-06-01"

def cf_request(method, path, body=None, account_id=None):
    return cf_api.request(method, path, body, account_id)

def result_of(envelope):
    if isinstance(envelope, dict):
        if "__cf_error" in envelope:
            raise SystemExit("Cloudflare API error: " + str(envelope["__cf_error"])[:500])
        if envelope.get("success") is False:
            raise SystemExit("Cloudflare API error: " + json.dumps(envelope.get("errors"))[:500])
        return envelope.get("result", envelope)
    return envelope

def pick_account(explicit):
    if explicit:
        return explicit
    env_id = cf_api.env_account_id()
    if env_id:
        return env_id
    if os.path.exists(CFG_PATH):
        with open(CFG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh).get("account_id")
        if saved:
            return saved
    accounts = result_of(cf_request("GET", "/accounts")) or []
    return choose_account(accounts)

def choose_account(accounts):
    """Pick the single visible account, or stop with an actionable hint.

    Zero visible accounts usually means the token's Account Resources do
    not include the account, or it lacks Account Settings: Read; saying
    "multiple accounts" there would send the user down the wrong path."""
    if len(accounts) == 1:
        return accounts[0]["id"]
    if not accounts:
        raise SystemExit(
            "no Cloudflare account is visible to this token. Check that the "
            "token's Account Resources include your account and that it has "
            "Account Settings: Read (the 'Edit Cloudflare Workers' template "
            "includes it), or re-run with --account-id <id> (the id is in "
            "your dashboard URL)."
        )
    listing = ", ".join(f"{a.get('name')} ({a.get('id')})" for a in accounts)
    raise SystemExit(
        "multiple Cloudflare accounts visible; re-run with --account-id. Accounts: " + listing
    )

def ensure_subdomain(account_id, wanted):
    got = cf_request("GET", f"/accounts/{account_id}/workers/subdomain", account_id=account_id)
    subdomain = None
    if isinstance(got, dict) and "__cf_error" not in got:
        inner = got.get("result", got)
        if isinstance(inner, dict):
            subdomain = inner.get("subdomain")
    if subdomain:
        return subdomain
    if wanted:
        put = cf_request(
            "PUT", f"/accounts/{account_id}/workers/subdomain",
            {"subdomain": wanted}, account_id=account_id)
        if isinstance(put, dict) and "__cf_error" not in put:
            inner = put.get("result", put)
            if isinstance(inner, dict) and inner.get("subdomain"):
                return inner["subdomain"]
        detail = put.get("__cf_error", "") if isinstance(put, dict) else ""
        raise SystemExit(
            "could not set the workers.dev subdomain via API"
            + (f" ({detail})" if detail else "")
            + ". Create one in the dashboard (Workers & Pages -> choose a subdomain), then re-run."
        )
    raise SystemExit(
        "this Cloudflare account has no workers.dev subdomain yet. "
        "Create one in the dashboard (Workers & Pages -> choose a subdomain), "
        "or re-run with --workers-subdomain <name>."
    )

def ensure_d1(account_id, name):
    dbs = result_of(cf_request(
        "GET", f"/accounts/{account_id}/d1/database", account_id=account_id)) or []
    for db in dbs:
        if db.get("name") == name:
            return db["uuid"]
    created = result_of(cf_request(
        "POST", f"/accounts/{account_id}/d1/database", {"name": name}, account_id=account_id))
    return created["uuid"]

def apply_schema(account_id, d1_id):
    with open(os.path.join(ROOT, "worker", "schema.sql"), encoding="utf-8") as fh:
        schema = fh.read()
    # Multi-statement SQL with no params runs as one batch.
    result_of(cf_request(
        "POST", f"/accounts/{account_id}/d1/database/{d1_id}/query",
        {"sql": schema}, account_id=account_id))

def ensure_secret(path=None):
    path = path or SECRET_PATH
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            secret = fh.read().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
            raise SystemExit("invalid webhook secret file (expect 1–256 A-Z, a-z, 0-9, _ or -)")
        return secret
    secret = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secret + "\n")
    return secret

def parse_id_list(raw, flag, *, group=False):
    ids = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not re.fullmatch(r"-?[0-9]+", part):
            raise SystemExit(f"{flag}: {part!r} is not a numeric Telegram id")
        value = int(part)
        if group and not -(2**52) < value < 0:
            raise SystemExit(f"{flag}: {value} must be a negative Telegram group id")
        if not group and not 0 < value < 2**52:
            raise SystemExit(f"{flag}: {value} must be a positive Telegram user/bot id")
        if value not in ids:
            ids.append(value)
    return ids

def parse_owner_ids(raw):
    ids = parse_id_list(raw, "--owner-ids")
    if not ids:
        raise SystemExit("--owner-ids must list at least one numeric Telegram user id; "
                         "get yours using tg.py get-updates before setting the webhook")
    return ids

def seed_allowlist(account_id, d1_id, owner_ids, allowed_ids, partner_bot_ids=()):
    """Initialize an empty allowlist; redeploys neither revive nor demote IDs."""
    rows = ([(i, "owner") for i in owner_ids] + [(i, "member") for i in allowed_ids]
            + [(i, "bot") for i in partner_bot_ids])
    if not owner_ids or len({i for i, _ in rows}) != len(rows):
        raise SystemExit("provide at least one owner and don't assign multiple seed roles to the same id")
    # D1 has per-query parameter limits; all interpolated values here are
    # checked numeric IDs and fixed role names, never free-form SQL text.
    if not all(type(i) is int and 0 < i < 2**52 for i, _ in rows):
        raise SystemExit("invalid Telegram id in allowlist seeds")
    values = ", ".join(f"({i}, '{role}')" for i, role in rows)
    cf_api.d1_query(account_id, d1_id, (
        "WITH seed(user_id, role) AS (VALUES " + values + ")"
        " INSERT OR IGNORE INTO allowlist (user_id, role, note, added_at)"
        " SELECT user_id, role, 'deploy seed', unixepoch() FROM seed"
        " WHERE NOT EXISTS (SELECT 1 FROM allowlist)"
    ))
    got = cf_api.d1_query(account_id, d1_id,
                          "SELECT user_id FROM allowlist WHERE role='owner' LIMIT 1")
    if not got.get("results"):
        raise SystemExit("D1 has an allowlist but no owner. Add a verified owner with "
                         "queue.py allowlist before switching this Worker to D1-only authorization.")

def build_metadata(d1_id, secret, bot_username, bot_id, *, strict_commands=True, partner_chat_ids=()):
    return {
        "main_module": "worker.js",
        "compatibility_date": COMPATIBILITY_DATE,
        "bindings": [
            {"type": "d1", "name": "DB", "id": d1_id},
            {"type": "secret_text", "name": "WEBHOOK_SECRET", "text": secret},
            {"type": "plain_text", "name": "BOT_USERNAME", "text": bot_username},
            {"type": "plain_text", "name": "BOT_ID", "text": str(bot_id)},
            {"type": "plain_text", "name": "STRICT_COMMANDS", "text": "1" if strict_commands else "0"},
            {"type": "plain_text", "name": "PARTNER_CHAT_IDS", "text": ",".join(map(str, partner_chat_ids))},
        ],
        "keep_bindings": ["secret_text", "secret_key"],
    }

def upload_worker(account_id, worker_name, metadata):
    with open(os.path.join(ROOT, "worker", "worker.js"), encoding="utf-8") as fh:
        code_text = fh.read()
    result_of(cf_api.upload_worker(account_id, worker_name, code_text, metadata))

def enable_subdomain_route(account_id, worker_name):
    posted = cf_request(
        "POST", f"/accounts/{account_id}/workers/scripts/{worker_name}/subdomain",
        {"enabled": True, "previews_enabled": False}, account_id=account_id)
    if isinstance(posted, dict) and "__cf_error" in posted:
        # Re-deploys can hit "already enabled" conflicts; verify state
        # instead of failing.
        got = cf_request(
            "GET", f"/accounts/{account_id}/workers/scripts/{worker_name}/subdomain",
            account_id=account_id)
        inner = got.get("result", got) if isinstance(got, dict) else {}
        if isinstance(inner, dict) and inner.get("enabled"):
            return
        raise SystemExit("could not enable workers.dev route: " + str(posted["__cf_error"])[:300])

def verify(base_url):
    last = None
    for _ in range(6):
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=10) as resp:
                health = json.loads(resp.read())
            with urllib.request.urlopen(base_url + "/peek", timeout=10) as resp:
                peek = json.loads(resp.read())
            if health.get("ok") and peek.get("ok"):
                return peek
            last = (health, peek)
        except Exception as exc:  # propagation delay is normal right after deploy
            last = str(exc)
        time.sleep(5)
    raise SystemExit(f"worker deployed but {base_url}/health did not verify: {last}")

def build_set_webhook_payload(url, secret):
    return {
        "url": url,
        "secret_token": secret,
        "allowed_updates": list(WEBHOOK_UPDATES),
        "drop_pending_updates": False,
    }

def telegram_set_webhook(bot_token, url, secret, opener=None):
    """Self-managed convenience: set the Telegram webhook directly.
    Only for runs on your own machine with BOT_TOKEN in your own
    environment - inside Muse use tg.py (vault-backed) instead."""
    data = json.dumps(build_set_webhook_payload(url, secret)).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/setWebhook",
        data=data, headers={"Content-Type": "application/json"}, method="POST")
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def preflight_or_exit(account_id):
    """Direct mode: fail fast with actionable hints before mutating."""
    if cf_api.mode() != "direct":
        return
    failed = [(n, d) for n, ok, d in cf_api.preflight(account_id) if not ok]
    if failed:
        lines = "\n".join(f"  - {n}: {d}" for n, d in failed)
        raise SystemExit(
            "preflight failed (fix these, then re-run; deploy is idempotent):\n"
            + lines + "\nRun tools/doctor.py for a full diagnosis.")

def main():
    ap = argparse.ArgumentParser(description="Deploy telegram bridge to Cloudflare")
    ap.add_argument("--bot-username", required=True, help="without @")
    ap.add_argument("--bot-id", type=int, required=True)
    ap.add_argument("--owner-ids", required=True, help="initial owners, only used when D1 allowlist is empty")
    ap.add_argument("--allowed-ids", default="", help="initial member IDs, only used for an empty allowlist")
    ap.add_argument("--partner-bot-ids", default="", help="initial partner bot IDs, only used for an empty allowlist")
    ap.add_argument("--partner-chat-ids", default="", help="negative group IDs allowed for bot-to-bot tasks")
    ap.add_argument("--allow-bare-commands", dest="strict_commands", action="store_false",
                               help="accept bare group commands (single-bot groups only)")
    ap.add_argument("--account-id")
    ap.add_argument("--workers-subdomain")
    ap.add_argument("--worker-name", default="muse-telegram-worker")
    ap.add_argument("--set-webhook", action="store_true",
                    help="after deploying, set the Telegram webhook using BOT_TOKEN "
                         "from the environment (self-managed runs on your own machine)")
    ap.add_argument("--config-out", help="where to write the bridge config "
                    "(multi-bridge: use tools/config-<name>.json per bridge)")
    ap.add_argument("--secret-file", help="webhook secret file path "
                    "(multi-bridge: one per bridge)")
    ap.add_argument("--skip-preflight", action="store_true",
                    help="skip direct-mode token/permission preflight")
    ap.add_argument("--d1-name", default="muse-telegram-queue")
    args = ap.parse_args()

    owner_ids = parse_owner_ids(args.owner_ids)
    allowed_ids = parse_id_list(args.allowed_ids, "--allowed-ids")
    partner_bot_ids = parse_id_list(args.partner_bot_ids, "--partner-bot-ids")
    partner_chat_ids = parse_id_list(args.partner_chat_ids, "--partner-chat-ids", group=True)
    bot_username = args.bot_username.strip().removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", bot_username):
        raise SystemExit("--bot-username must be a valid Telegram username")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", args.worker_name):
        raise SystemExit("--worker-name must be a valid workers.dev DNS label")
    if not 0 < args.bot_id < 2**52:
        raise SystemExit("--bot-id must be the bot's positive numeric id "
                         "(from BotFather's token prefix or `tg.py get-me`)")

    account_id = pick_account(args.account_id)
    if not args.skip_preflight:
        preflight_or_exit(account_id)
    subdomain = ensure_subdomain(account_id, args.workers_subdomain)
    d1_id = ensure_d1(account_id, args.d1_name)
    apply_schema(account_id, d1_id)
    # Verify the queue schema before uploading the Worker.
    try:
        cf_api.d1_query(account_id, d1_id, "SELECT kind, sender_role FROM updates LIMIT 0")
    except SystemExit as exc:
        raise SystemExit("unable to verify queue schema; use a fresh development D1: " + str(exc)) from exc
    seed_allowlist(account_id, d1_id, owner_ids, allowed_ids, partner_bot_ids)
    secret_path = args.secret_file or SECRET_PATH
    secret = ensure_secret(secret_path)
    metadata = build_metadata(d1_id, secret, bot_username, args.bot_id,
                              strict_commands=args.strict_commands, partner_chat_ids=partner_chat_ids)
    upload_worker(account_id, args.worker_name, metadata)
    enable_subdomain_route(account_id, args.worker_name)

    base_url = f"https://{args.worker_name}.{subdomain}.workers.dev"
    peek = verify(base_url)

    webhook_result = None
    if args.set_webhook:
        bot_token = cf_api._getenv("BOT_TOKEN")
        if not bot_token:
            raise SystemExit("--set-webhook needs BOT_TOKEN in the environment "
                             "(your own machine only; inside Muse use tg.py set-webhook)")
        webhook_result = telegram_set_webhook(
            bot_token, base_url + "/tg-webhook", secret)
        if not webhook_result.get("ok"):
            raise SystemExit("setWebhook failed: " + json.dumps(webhook_result)[:400])

    config = {
        "d1_id": d1_id,
        "account_id": account_id,
        "worker_name": args.worker_name,
        "worker_base_url": base_url,
        "bot_id": args.bot_id,
        "bot_username": bot_username,
    }
    cfg_out = args.config_out or CFG_PATH
    with open(cfg_out, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, ensure_ascii=False)

    print(json.dumps({
        "ok": True,
        "worker_base_url": base_url,
        "d1_id": d1_id,
        "account_id": account_id,
        "peek": peek,
        "webhook": webhook_result,
        "secret_file": secret_path,
        "config_file": cfg_out,
        "next": [
            "install hook (hooks/telegram-queue.sh -> ~/hooks/scripts/, hooks.add poll_interval_secs=5, dry_run, enable)",
            f"tg.py set-webhook --url {base_url}/tg-webhook --secret-file {secret_path}",
            "tg.py get-webhook-info, then send the bot a real message",
        ],
    }, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main())
