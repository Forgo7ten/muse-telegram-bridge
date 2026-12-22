"""Authenticated HTTP API + counts-only peek for the Muse hook.

This is the gateway's external trust boundary (exposed via the
reverse proxy), so requests are validated here, once: bearer auth,
Content-Length / body size, JSON object shape, parameter types and
ranges, bot ownership. Internal layers trust these results.
Responses close the connection: clients are a 5-second hook poll
and occasional agent calls, so keep-alive buys nothing and closing
removes a whole class of unread-body desync bugs. A socket timeout
bounds slow connections.
"""
import hashlib
import hmac
import json
import logging
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("gateway")

MAX_BODY_BYTES = 256 * 1024
SOCKET_TIMEOUT_SECS = 10

_DIGITS_RE = re.compile(r"[0-9]+")


class ApiError(Exception):
    def __init__(self, status, error):
        super().__init__(error)
        self.status = status
        self.error = error


def _require_int(body, key, required=True, min_value=None, max_value=None,
                 nonzero=False):
    value = body.get(key)
    if value is None:
        if required:
            raise ApiError(400, f"missing_{key}")
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError(400, f"invalid_{key}")
    if nonzero and value == 0:
        raise ApiError(400, f"invalid_{key}")
    if min_value is not None and value < min_value:
        raise ApiError(400, f"invalid_{key}")
    if max_value is not None and value > max_value:
        raise ApiError(400, f"invalid_{key}")
    return value


def _pos_int(body, key, required=True):
    return _require_int(body, key, required, min_value=1)


def _chat_id(body, key="chat_id", required=True):
    # Chat ids may be negative (groups) but never zero.
    return _require_int(body, key, required, nonzero=True)


def _require_str(body, key, required=True, default="", max_length=None):
    value = body.get(key)
    if value is None:
        if required:
            raise ApiError(400, f"missing_{key}")
        return default
    if not isinstance(value, str) or (required and not value):
        raise ApiError(400, f"invalid_{key}")
    if max_length is not None and len(value) > max_length:
        raise ApiError(400, f"invalid_{key}")
    return value


def _optional_limit(body, default, max_value):
    value = _require_int(body, "limit", False,
                         min_value=1, max_value=max_value)
    return default if value is None else value


class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    serving = False

    def serve_forever(self, poll_interval=0.5):
        self.serving = True
        try:
            super().serve_forever(poll_interval)
        finally:
            self.serving = False


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "muse-telegram-gateway"
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_SECS

    @property
    def gw(self):
        return self.server.gateway

    def log_request(self, code="-", size="-"):
        # Path only (no query), never bodies/tokens/payloads. 200 OK
        # /peek and /health are polled every 5 s per bot (~170k/day
        # across 10 bots): keep them at DEBUG so journald stays clean.
        path = urllib.parse.urlsplit(self.path).path
        status = code.value if hasattr(code, "value") else code
        if path in ("/peek", "/health") and status == 200:
            log.debug("%s %s %s", self.command, path, status)
        else:
            log.info("%s %s %s", self.command, path, status)

    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("cache-control", "no-store")
        self.send_header("connection", "close")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        if self.headers.get("transfer-encoding"):
            raise ApiError(400, "unsupported_transfer_encoding")
        lengths = self.headers.get_all("content-length") or []
        if len(lengths) > 1:
            raise ApiError(400, "duplicate_content_length")
        if not lengths:
            return {}
        raw_length = lengths[0].strip()
        # Pure digits only: a negative or junk length must never
        # reach rfile.read() (read(-1) reads to EOF).
        if not _DIGITS_RE.fullmatch(raw_length):
            raise ApiError(400, "bad_content_length")
        length = int(raw_length)
        if length == 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large")
        raw = self.rfile.read(length)
        if len(raw) < length:
            raise ApiError(400, "truncated_body")
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(400, "bad_json")
        if not isinstance(body, dict):
            raise ApiError(400, "body_must_be_object")
        return body

    def _authenticate(self):
        header = (self.headers.get("authorization") or "").strip()
        scheme, sep, token = header.partition(" ")
        token = token.strip()
        if not sep or scheme.lower() != "bearer" or not token:
            raise ApiError(401, "unauthorized")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        matched = None
        for client in self.gw.config.clients:
            if hmac.compare_digest(digest, client.token_sha256):
                matched = client
        if matched is None:
            raise ApiError(401, "unauthorized")
        return matched

    def _own_bot(self, client, bot_id, required=True):
        """A bot_id that must belong to the client; required wherever
        update_id alone would be ambiguous (unique only per bot)."""
        if bot_id is None:
            if required:
                raise ApiError(400, "missing_bot_id")
            return None
        if bot_id not in client.bot_ids:
            raise ApiError(403, "bot_not_owned_by_client")
        return bot_id

    def _handle(self, dispatch):
        try:
            dispatch()
        except ApiError as exc:
            self._send_json({"ok": False, "error": exc.error}, exc.status)
        except TimeoutError:
            self.close_connection = True
            try:
                self._send_json({"ok": False, "error": "request_timeout"}, 408)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("unhandled %s error", self.command)
            try:
                self._send_json({"ok": False, "error": "internal_error"}, 500)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def do_GET(self):
        self._handle(self._dispatch_get)

    def do_POST(self):
        self._handle(self._dispatch_post)

    def _not_found(self):
        raise ApiError(404, "not_found")

    do_PUT = do_PATCH = do_DELETE = lambda self: self._handle(self._not_found)

    def _peek_client(self, query):
        client_id = (query.get("client_id") or [None])[0]
        if not client_id:
            raise ApiError(400, "missing_client_id")
        client = self.gw.config.client(client_id)
        if client is None:
            raise ApiError(404, "unknown_client")
        return client

    def _query_bot_id(self, client, query, required=False):
        raw = (query.get("bot_id") or [None])[0]
        if raw is None:
            if required:
                raise ApiError(400, "missing_bot_id")
            return None
        if not _DIGITS_RE.fullmatch(raw) or int(raw) <= 0:
            raise ApiError(400, "invalid_bot_id")
        return self._own_bot(client, int(raw))

    def _dispatch_get(self):
        parts = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parts.query)
        if parts.path == "/health":
            self._send_json({"ok": True})
        elif parts.path == "/peek":
            client = self._peek_client(query)
            self._send_json(self.gw.peek(
                client, self._query_bot_id(client, query)))
        elif parts.path == "/api/status":
            self._send_json(self.gw.status(self._authenticate()))
        elif parts.path == "/api/stats":
            self._send_json(self.gw.stats(self._authenticate()))
        elif parts.path == "/api/allowlist":
            client = self._authenticate()
            bot_id = self._query_bot_id(client, query, required=True)
            self._send_json(self.gw.allowlist_list(client, bot_id))
        elif parts.path == "/api/bus/peers":
            self._send_json(self.gw.bus_peers(self._authenticate()))
        else:
            raise ApiError(404, "not_found")

    def _dispatch_post(self):
        path = urllib.parse.urlsplit(self.path).path
        routes = {
            "/api/claim", "/api/touch", "/api/done", "/api/fail",
            "/api/cleanup", "/api/allowlist", "/api/allowlist/remove",
            "/api/bus/create", "/api/bus/claim", "/api/bus/touch",
            "/api/bus/complete", "/api/bus/fail", "/api/bus/list",
            "/api/bus/ack-report", "/api/bus/stats",
            "/api/bus/claim-orchestration", "/api/bus/claim-task",
        }
        if path not in routes:
            raise ApiError(404, "not_found")
        client = self._authenticate()
        body = self._read_body()
        gw = self.gw

        if path == "/api/claim":
            bot_id = self._own_bot(client, _pos_int(body, "bot_id", False),
                                   required=False)
            result = gw.claim(client, _optional_limit(body, 10, 50), bot_id)
        elif path == "/api/touch":
            result = gw.touch(
                client, _require_str(body, "claim_token", max_length=128),
                self._own_bot(client, _pos_int(body, "bot_id")),
                _pos_int(body, "update_id", False))
        elif path == "/api/done":
            result = gw.done(
                client, _pos_int(body, "update_id"),
                _require_str(body, "claim_token", max_length=128),
                self._own_bot(client, _pos_int(body, "bot_id")),
                _pos_int(body, "reply_message_id", False))
        elif path == "/api/fail":
            result = gw.fail(
                client, _pos_int(body, "update_id"),
                _require_str(body, "claim_token", max_length=128),
                self._own_bot(client, _pos_int(body, "bot_id")),
                _require_str(body, "error", False, max_length=500))
        elif path == "/api/cleanup":
            days = _require_int(body, "days", False,
                                min_value=1, max_value=3650)
            result = gw.cleanup(client, 7 if days is None else days)
        elif path == "/api/allowlist":
            role = _require_str(body, "role", False, "member", max_length=16)
            if role not in ("owner", "member", "bot"):
                raise ApiError(400, "invalid_role")
            result = gw.allowlist_add(
                client,
                self._own_bot(client, _pos_int(body, "bot_id")),
                _pos_int(body, "user_id"), role,
                _require_str(body, "note", False, max_length=500))
        elif path == "/api/allowlist/remove":
            result = gw.allowlist_remove(
                client,
                self._own_bot(client, _pos_int(body, "bot_id")),
                _pos_int(body, "user_id"))
        elif path == "/api/bus/create":
            from_bot = self._own_bot(client, _pos_int(body, "from_bot"))
            to_bot = _pos_int(body, "to_bot")
            if gw.config.bot(to_bot) is None:
                raise ApiError(400, "unknown_to_bot")
            origin_role = body.get("origin_role")
            if origin_role is not None and origin_role not in (
                    "owner", "member", "bot"):
                raise ApiError(400, "invalid_origin_role")
            result = gw.bus_create(
                client, from_bot, to_bot,
                _chat_id(body, "chat_id", False),
                _pos_int(body, "reply_to", False),
                _require_str(body, "task", max_length=8000),
                origin_user_id=_pos_int(body, "origin_user_id", False),
                origin_role=origin_role)
        elif path == "/api/bus/claim":
            result = gw.bus_claim(
                client, self._own_bot(client, _pos_int(body, "bot_id")),
                _optional_limit(body, 5, 20))
        elif path == "/api/bus/touch":
            result = gw.bus_touch(
                client, _pos_int(body, "task_id"),
                _require_str(body, "claim_token", max_length=128))
        elif path == "/api/bus/complete":
            result = gw.bus_complete(
                client, _pos_int(body, "task_id"),
                _require_str(body, "claim_token", max_length=128),
                _require_str(body, "result", max_length=8000))
        elif path == "/api/bus/fail":
            result = gw.bus_fail(
                client, _pos_int(body, "task_id"),
                _require_str(body, "claim_token", max_length=128),
                _require_str(body, "error", False, max_length=500))
        elif path == "/api/bus/list":
            as_who = _require_str(body, "as", False, "both", max_length=16)
            if as_who not in ("assigner", "worker", "both"):
                raise ApiError(400, "invalid_as")
            unreported = body.get("unreported_only", False)
            if not isinstance(unreported, bool):
                raise ApiError(400, "invalid_unreported_only")
            result = gw.bus_list(
                client, self._own_bot(client, _pos_int(body, "bot_id")),
                as_who, _optional_limit(body, 50, 200),
                unreported_only=unreported)
        elif path == "/api/bus/ack-report":
            result = gw.bus_ack_report(client, _pos_int(body, "task_id"))
        elif path == "/api/bus/stats":
            result = gw.bus_stats(
                client, self._own_bot(client, _pos_int(body, "bot_id")))
        elif path == "/api/bus/claim-orchestration":
            result = gw.bus_claim_orchestration(
                client, _chat_id(body, "chat_id"),
                _pos_int(body, "message_id"),
                self._own_bot(client, _pos_int(body, "bot_id")))
        elif path == "/api/bus/claim-task":
            result = gw.bus_claim_task(
                client, _pos_int(body, "task_id"),
                self._own_bot(client, _pos_int(body, "bot_id")))
        self._send_json(result)


def make_server(gateway, host=None, port=None):
    httpd = GatewayHTTPServer(
        (host if host is not None else gateway.config.host,
         port if port is not None else gateway.config.port),
        GatewayHandler)
    httpd.gateway = gateway
    gateway.httpd = httpd
    return httpd
