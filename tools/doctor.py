#!/usr/bin/env python3
"""Diagnose a muse-telegram-bridge setup (VPS gateway).

Checks:
  - tools/config.json completeness (gateway_base_url, client_id,
    bot_id, bot_username, owner_ids; base URL https or loopback http)
  - client token availability (env or client_token_file; value never
    printed)
  - bot identity: Telegram getMe (via tools/tg.py) matches config
    bot_id/bot_username
  - gateway reachability: GET /health and counts-only GET /peek
  - authenticated queue stats (client token accepted and scoped)
  - poller status: GET /api/status; this bot's last_poll_at fresh
    (<=180s) and last_error not a 409/401

Usage: doctor.py [--json] [--config PATH]
Exit code 0 when every check passes.
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gateway_api

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.environ.get("TELEGRAM_BRIDGE_CONFIG") or os.path.join(HERE, "config.json")

POLL_STALE_SECS = 180


def load_cfg(path=None):
    cfg_path = os.path.expanduser(
        path or os.environ.get("TELEGRAM_BRIDGE_CONFIG") or CFG_PATH)
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _is_pos_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def check_config(cfg):
    required = ["gateway_base_url", "client_id", "bot_id", "bot_username",
                "owner_ids"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        return ("config", False, "tools/config.json missing fields: "
                + ", ".join(missing)
                + " (fill from tools/config.example.json; see docs/vps.md)")
    unknown = sorted(set(cfg) - gateway_api.ALLOWED_CFG_KEYS)
    if unknown:
        return ("config", False,
                f"tools/config.json has unknown keys {unknown} "
                f"(allowed: {sorted(gateway_api.ALLOWED_CFG_KEYS)})")
    if not isinstance(cfg["client_id"], str) or not cfg["client_id"].strip():
        return ("config", False, "client_id must be a non-empty string")
    if not _is_pos_int(cfg["bot_id"]):
        return ("config", False, "bot_id must be the bot's positive numeric id")
    if not isinstance(cfg["bot_username"], str) \
            or not cfg["bot_username"].strip().lstrip("@"):
        return ("config", False, "bot_username must be a non-empty string")
    owners = cfg["owner_ids"]
    if not isinstance(owners, list) or not owners \
            or not all(_is_pos_int(v) for v in owners):
        return ("config", False,
                "owner_ids must be a non-empty list of positive numeric "
                "Telegram user ids (get yours from @userinfobot)")
    for key in ("allowed_ids", "partner_bot_ids"):
        val = cfg.get(key)
        if val is not None and (not isinstance(val, list)
                                or not all(_is_pos_int(v) for v in val)):
            return ("config", False,
                    f"{key} must be a list of positive numeric Telegram ids")
    url_error = gateway_api.base_url_error(cfg["gateway_base_url"])
    if url_error:
        return ("config", False, url_error)
    return ("config", True, "tools/config.json complete")


def check_token(cfg):
    try:
        gateway_api.client_token(cfg)
    except SystemExit as exc:
        return ("client_token", False, str(exc))
    source = "env " + gateway_api.TOKEN_ENV \
        if os.environ.get(gateway_api.TOKEN_ENV, "").strip() \
        else "client_token_file"
    return ("client_token", True, f"present via {source} (value not shown)")


def _default_tg_call(method):
    import tg  # lazy: resolves the vault credential / BOT_TOKEN
    return tg.call(method)


def check_bot_identity(cfg, tg_call=None):
    name = "telegram/getMe"
    if not _is_pos_int(cfg.get("bot_id")) \
            or not isinstance(cfg.get("bot_username"), str) \
            or not cfg["bot_username"]:
        return (name, False,
                "cannot verify bot identity: config bot_id/bot_username "
                "missing or invalid (fix the config check first)")
    call = tg_call if tg_call is not None else _default_tg_call
    try:
        body = call("getMe")
    except Exception as exc:  # vault/BOT_TOKEN/network: report, don't crash
        return (name, False,
                f"getMe call failed ({type(exc).__name__}: {exc}); check "
                "the bot token source (custom.telegram-bot vault "
                "credential inside Muse, or BOT_TOKEN outside it) and "
                "network/proxy reachability of api.telegram.org")
    if body.get("ok") is False:
        return (name, False,
                f"getMe rejected by Telegram: error_code="
                f"{body.get('error_code')} {body.get('description', '')!r}; "
                "check the bot token is this bot's current token")
    result = body["result"]
    want_username = cfg["bot_username"].strip().lstrip("@")
    if result["id"] != cfg["bot_id"] \
            or result["username"].lower() != want_username.lower():
        return (name, False,
                f"getMe says id={result['id']} username=@{result['username']}, "
                f"config says bot_id={cfg['bot_id']} "
                f"bot_username=@{want_username}; the token and config "
                "belong to different bots")
    return (name, True,
            f"getMe matches config: @{result['username']} (id {result['id']})")


def check_gateway_http(cfg):
    results = []
    for name, path in (("gateway/health", "/health"),
                       ("gateway/peek", gateway_api.peek_path(cfg))):
        try:
            body = gateway_api.request(cfg, "GET", path, auth=False, timeout=10)
        except SystemExit as exc:
            results.append((name, False,
                            f"{exc} - check the gateway service, reverse "
                            "proxy and gateway_base_url"))
            continue
        ok = bool(body.get("ok"))
        results.append((name, ok, json.dumps(body)[:200] if ok
                        else f"unexpected body: {body}"))
    return results


def check_auth_stats(cfg):
    try:
        body = gateway_api.request(cfg, "GET", "/api/stats", timeout=10)
    except SystemExit as exc:
        return ("gateway/auth_stats", False, str(exc))
    if body.get("ok"):
        return ("gateway/auth_stats", True,
                "client token accepted; stats=" + json.dumps(body["stats"]))
    return ("gateway/auth_stats", False,
            f"gateway rejected the client token: {body.get('error')} "
            "(token_sha256 in the gateway config must be sha256 of this token)")


def check_poller_status(cfg, now=None):
    """GET /api/status: this bot's poller must have polled within
    POLL_STALE_SECS and must not be stuck on 409/401."""
    name = "gateway/poller"
    try:
        body = gateway_api.request(cfg, "GET", "/api/status", timeout=10)
    except SystemExit as exc:
        return (name, False, str(exc))
    if not body.get("ok"):
        return (name, False,
                f"/api/status rejected: {body.get('error')} (client token "
                "must be accepted and scoped to this client)")
    entries = [e for e in body["bots"] if e["bot_id"] == cfg.get("bot_id")]
    if not entries:
        return (name, False,
                f"/api/status has no poller entry for bot_id "
                f"{cfg.get('bot_id')} (entries for: "
                f"{[e['bot_id'] for e in body['bots']]}); check the "
                "gateway config polls this bot")
    entry = entries[0]
    error_text = entry["last_error"] or ""
    has_409 = bool(re.search(r"\b409\b", error_text))
    has_401 = bool(re.search(r"\b401\b", error_text))
    if has_409 or has_401:
        hint = ("409: another poller or a webhook is consuming this "
                "bot's updates - stop the duplicate / delete the webhook"
                if has_409 else
                "401: the gateway's bot token is invalid/revoked - "
                "update it in the gateway config")
        return (name, False, f"bot {entry['bot_id']} poller "
                f"last_error={error_text!r}; {hint}")
    if entry["last_poll_at"] is None:
        return (name, False,
                f"bot {entry['bot_id']} poller has never polled "
                f"successfully (last_error={error_text or None!r}, "
                f"next_offset={entry['next_offset']}); check the gateway "
                "service logs and bot token")
    age = (time.time() if now is None else now) - entry["last_poll_at"]
    if age > POLL_STALE_SECS:
        return (name, False,
                f"bot {entry['bot_id']} poller last polled {int(age)}s "
                f"ago (>{POLL_STALE_SECS}s; last_error="
                f"{error_text or None!r}, next_offset="
                f"{entry['next_offset']}); the poller is stuck - check "
                "the gateway service and its network")
    detail = (f"bot {entry['bot_id']} last_poll_at {int(age)}s ago, "
              f"next_offset={entry['next_offset']}")
    if error_text:
        detail += f"; WARNING last_error={error_text!r} (polling since recovered)"
    return (name, True, detail)


def run_checks(cfg=None, tg_call=None, now=None):
    """All checks as (name, ok, detail) tuples. tg_call is injectable
    for tests; now overrides the clock for poller freshness."""
    cfg = load_cfg() if cfg is None else cfg
    if not isinstance(cfg, dict):
        cfg = {}
    checks = [check_config(cfg), check_token(cfg),
              check_bot_identity(cfg, tg_call)]
    if gateway_api.base_url_error(cfg.get("gateway_base_url")) is None:
        checks.extend(check_gateway_http(cfg))
        checks.append(check_auth_stats(cfg))
        checks.append(check_poller_status(cfg, now=now))
    return checks


def main(argv=None):
    ap = argparse.ArgumentParser(description="Diagnose the telegram bridge setup")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    ap.add_argument("--config", help="bridge config path")
    args = ap.parse_args(argv)

    checks = run_checks(load_cfg(args.config))
    all_ok = all(ok for _, ok, _ in checks)
    if args.json:
        print(json.dumps({"ok": all_ok, "checks": [
            {"name": n, "ok": ok, "detail": d} for n, ok, d in checks]},
            ensure_ascii=False, indent=2))
    else:
        for name, ok, detail in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
        print("ALL PASS" if all_ok else
              "SOME CHECKS FAILED - see hints above / docs/vps.md")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
