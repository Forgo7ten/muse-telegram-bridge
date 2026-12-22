#!/usr/bin/env python3
"""Client for the VPS gateway HTTP API (agent side, stdlib only).

Config (non-secret ids) lives in config.json next to this file:
  {"gateway_base_url": "https://bridge.example.com",
   "client_id": "king-main", "bot_id": 123456789,
   "bot_username": "...", "owner_ids": [...],
   "client_token_file": "~/.config/muse-telegram-bridge/client-token"}

The client bearer token comes from the TELEGRAM_BRIDGE_CLIENT_TOKEN
environment variable, or from client_token_file (keep it chmod 600,
outside the repo). The gateway stores only the token's sha256.

gateway_base_url is validated once, in load_cfg: https, or plain
http to an exact loopback host for local development, so the token
never crosses a network in cleartext. Redirects are never followed,
so the Authorization header can never be forwarded to another host.
"""
import http.client
import ipaddress
import json
import os
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.environ.get("TELEGRAM_BRIDGE_CONFIG") or os.path.join(HERE, "config.json")
TOKEN_ENV = "TELEGRAM_BRIDGE_CLIENT_TOKEN"

ALLOWED_CFG_KEYS = {
    "gateway_base_url", "client_id", "bot_id", "bot_username",
    "owner_ids", "allowed_ids", "partner_bot_ids", "client_token_file",
}


def is_loopback_host(hostname):
    """Exact loopback test: 'localhost', 127.0.0.0/8, or ::1.
    Lookalikes (localhost.evil.example) are not loopback."""
    if isinstance(hostname, str) and hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def normalize_base_url(base):
    return base.strip().rstrip("/")


def base_url_error(base):
    """Error string if `base` is not an acceptable gateway_base_url,
    else None. Shared by load_cfg and doctor.py."""
    if not isinstance(base, str) or not base.strip():
        return ("gateway_base_url missing or not a string "
                "(expected e.g. https://bridge.example.com; see docs/vps.md)")
    parsed = urllib.parse.urlsplit(normalize_base_url(base))
    try:
        _ = parsed.port  # raises on a non-numeric / out-of-range port
    except ValueError:
        return "gateway_base_url is malformed (bad host or port)"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ("gateway_base_url must start with https:// "
                "(http:// is allowed only for a loopback host)")
    if parsed.username is not None or parsed.password is not None:
        return "gateway_base_url must not contain userinfo (user:pass@host)"
    if parsed.query or parsed.fragment:
        return "gateway_base_url must not contain a query string or fragment"
    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
        return ("gateway_base_url is plain http to a non-loopback host; "
                "the client token and message payloads would cross the "
                "network in cleartext - put the gateway behind HTTPS "
                "(docs/vps.md), or use http only with localhost / "
                "127.0.0.0/8 / ::1")
    return None


def load_cfg(path=None):
    cfg_path = os.path.expanduser(
        path or os.environ.get("TELEGRAM_BRIDGE_CONFIG") or CFG_PATH)
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except OSError as exc:
        raise SystemExit(f"cannot read bridge config {cfg_path}: {exc}") from None
    except ValueError as exc:
        raise SystemExit(f"bridge config {cfg_path} is not valid JSON: {exc}") from None
    if not isinstance(cfg, dict):
        raise SystemExit(f"bridge config {cfg_path} must be a JSON object")
    unknown = sorted(set(cfg) - ALLOWED_CFG_KEYS)
    if unknown:
        raise SystemExit(
            f"config.json: unknown keys {unknown} "
            f"(allowed: {sorted(ALLOWED_CFG_KEYS)})")
    error = base_url_error(cfg.get("gateway_base_url"))
    if error:
        raise SystemExit(f"config.json: {error}")
    cfg["gateway_base_url"] = normalize_base_url(cfg["gateway_base_url"])
    return cfg


def client_token(cfg):
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        return token
    token_file = cfg.get("client_token_file")
    if token_file:
        path = os.path.expanduser(str(token_file))
        try:
            with open(path, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise SystemExit(f"cannot read client_token_file {path}: {exc}") from None
        if token:
            return token
    raise SystemExit(
        f"no gateway client token: set {TOKEN_ENV} or client_token_file "
        "in config.json (see docs/vps.md)")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: returning None makes urllib raise
    HTTPError for the 3xx instead of re-issuing the request (with the
    Authorization header) at the Location target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_reply(raw, method, path, http_code=None):
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        where = f"HTTP {http_code}" if http_code else "reply is not JSON"
        raise SystemExit(f"gateway {method} {path}: {where}") from None
    if not isinstance(body, dict):
        raise SystemExit(f"gateway {method} {path}: reply is not a JSON object")
    return body


def request(cfg, method, path, body=None, auth=True, timeout=15):
    """One gateway API call. cfg comes from load_cfg (base URL already
    validated there). Returns the parsed JSON dict, including
    ok:false error bodies; raises SystemExit when the gateway cannot
    be reached, redirects, or replies with non-JSON."""
    url = normalize_base_url(cfg["gateway_base_url"]) + path
    headers = {"content-type": "application/json"}
    if auth:
        headers["authorization"] = "Bearer " + client_token(cfg)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    handlers = [_NoRedirect()]
    if is_loopback_host(urllib.parse.urlsplit(url).hostname):
        # Never route a local gateway through a proxy (Muse VMs set
        # https_proxy; a localhost target must stay local).
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            if 300 <= exc.code < 400:
                raise SystemExit(
                    f"gateway {method} {path}: HTTP {exc.code} redirect "
                    "refused (redirects are never followed; check "
                    "gateway_base_url / reverse proxy)") from None
            raw = exc.read()
        finally:
            exc.close()
        return _parse_reply(raw, method, path, http_code=exc.code)
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise SystemExit(f"gateway unreachable ({method} {path}): {reason}") from None
    return _parse_reply(raw, method, path)


def peek_path(cfg, endpoint="/peek"):
    """Counts-only peek path scoped to this client and bot."""
    params = [(k, cfg[k]) for k in ("client_id", "bot_id") if cfg.get(k)]
    return endpoint + ("?" + urllib.parse.urlencode(params) if params else "")
