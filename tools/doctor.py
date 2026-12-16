#!/usr/bin/env python3
"""Diagnose a muse-telegram-bridge setup, especially the self-managed
API-token route. Read-only by default; --write-test additionally
creates and deletes a scratch D1 database to prove write access.

Checks:
  - access mode (Muse connector vs direct API token) and, in direct
    mode, token validity + read permissions (Workers Scripts, D1,
    workers.dev subdomain)
  - tools/config.json completeness
  - Worker reachability: GET /health and /peek
  - queue stats via D1 (when config + access allow)
  - webhook-secret.txt presence

Usage:
  doctor.py [--write-test] [--json]

Exit code 0 when every check passes.
"""
import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cf_api

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CFG_PATH = os.path.join(HERE, "config.json")
SECRET_PATH = os.path.join(ROOT, "webhook-secret.txt")


def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def check_config(cfg):
    required = ["d1_id", "worker_base_url", "bot_id", "bot_username"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        return ("config", False, "tools/config.json missing fields: " + ", ".join(missing)
                + " (run tools/deploy.py, or fill from tools/config.example.json)")
    if (not isinstance(cfg.get("bot_id"), int)
            or isinstance(cfg.get("bot_id"), bool) or cfg["bot_id"] <= 0):
        return ("config", False, "bot_id must be the bot's positive numeric id")
    return ("config", True, "tools/config.json complete")


def check_worker_http(base_url):
    results = []
    for path in ("/health", "/peek"):
        try:
            with urllib.request.urlopen(base_url + path, timeout=10) as resp:
                body = json.loads(resp.read())
            ok = bool(body.get("ok"))
            results.append((f"worker{path}", ok, json.dumps(body)[:200] if ok else f"unexpected body: {body}"))
        except Exception as exc:
            results.append((f"worker{path}", False,
                            f"{exc} - check the workers.dev route is enabled and the URL is right"))
    return results


def check_queue(cfg):
    account_id = cfg.get("account_id") or cf_api.env_account_id()
    try:
        got = cf_api.d1_query(account_id, cfg["d1_id"],
                              "SELECT status, COUNT(*) AS n FROM updates GROUP BY status")
        return ("queue_stats", True, json.dumps(got.get("results", [])))
    except SystemExit as exc:
        return ("queue_stats", False, str(exc)[:300])


def check_allowlist(cfg):
    account_id = cfg.get("account_id") or cf_api.env_account_id()
    try:
        got = cf_api.d1_query(account_id, cfg["d1_id"],
                              "SELECT role, COUNT(*) AS n FROM allowlist GROUP BY role")
        counts = {row["role"]: row["n"] for row in got.get("results", [])}
        if not counts.get("owner"):
            return ("allowlist", False, "no D1 owner; provision a verified numeric owner before enabling your bridge")
        return ("allowlist", True, json.dumps(counts))
    except SystemExit as exc:
        return ("allowlist", False, str(exc)[:300])


def write_test(account_id):
    """Create + delete a scratch D1 database to prove write access."""
    name = "muse-bridge-permission-test"
    created = cf_api.request("POST", f"/accounts/{account_id}/d1/database",
                             {"name": name}, account_id=account_id)
    if not (isinstance(created, dict) and created.get("success")):
        hint = cf_api.explain_error(created)
        return ("write_test", False, hint or json.dumps(created)[:300])
    db_id = (created.get("result") or {}).get("uuid")
    if db_id:
        cf_api.request("DELETE", f"/accounts/{account_id}/d1/database/{db_id}",
                       account_id=account_id)
    return ("write_test", True, "created and deleted a scratch D1 database")


def run_checks(write=False):
    cfg = load_cfg()
    checks = []
    mode = cf_api.mode()
    checks.append(("access_mode", True, mode + (
        " (CF_API_TOKEN / vault)" if mode == "direct" else " (Muse Cloudflare connector)")))
    account_id = cfg.get("account_id") or cf_api.env_account_id()
    if mode == "direct":
        if account_id:
            checks.extend(cf_api.preflight(account_id))
        else:
            ok, detail = cf_api.verify_token()
            checks.append(("token_verify", ok, detail))
            checks.append(("account_id", False,
                           "set CF_ACCOUNT_ID (dashboard URL contains it) so permission probes can run"))
    checks.append(check_config(cfg))
    checks.append(("webhook_secret_file", os.path.exists(SECRET_PATH),
                   SECRET_PATH if os.path.exists(SECRET_PATH)
                   else "missing - deploy.py generates it, or create it with your WEBHOOK_SECRET value"))
    if cfg.get("worker_base_url"):
        checks.extend(check_worker_http(cfg["worker_base_url"]))
    if cfg.get("d1_id"):
        checks.append(check_queue(cfg))
        checks.append(check_allowlist(cfg))
    if write and account_id:
        checks.append(write_test(account_id))
    return checks


def main():
    ap = argparse.ArgumentParser(description="Diagnose the telegram bridge setup")
    ap.add_argument("--write-test", action="store_true",
                    help="also create+delete a scratch D1 database to prove write access")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args()

    checks = run_checks(write=args.write_test)
    all_ok = all(ok for _, ok, _ in checks)
    if args.json:
        print(json.dumps({"ok": all_ok, "checks": [
            {"name": n, "ok": ok, "detail": d} for n, ok, d in checks]}, ensure_ascii=False, indent=2))
    else:
        for name, ok, detail in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
        print("ALL PASS" if all_ok else "SOME CHECKS FAILED - see hints above / docs/troubleshooting.md")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
