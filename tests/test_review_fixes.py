"""Targeted regression tests for the independent-review fixes.

Each test maps to a review item (numbers in comments). In-process
gateway on an ephemeral port, fake Telegram transport, no network
beyond localhost, no real tokens.
"""
import hashlib
import http.client
import importlib.util
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import muse_telegram_gateway as gateway
from muse_telegram_gateway import telegram as tg_transport
gateway_api = load("gateway_api_review", "tools/gateway_api.py")
bus_cli = load("bus_review", "tools/bus.py")
doctor = load("doctor_review", "tools/doctor.py")

OWNER, MEMBER, STRANGER = 111, 222, 333
BOT1, BOT2 = 1001, 1002
TOKEN_A, TOKEN_B = "client-a-token", "client-b-token"
NOW = 1_700_000_000


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def raw_config(db_path, **top):
    cfg = {
        "listen": {"host": "127.0.0.1", "port": 0},
        "db_path": db_path,
        "clients": [
            {"client_id": "client-a", "token_sha256": sha(TOKEN_A),
             "bots": [{"bot_id": BOT1, "username": "bot_one",
                       "bot_token": "111:fake-a", "owner_ids": [OWNER],
                       "allowed_ids": [MEMBER], "partner_bot_ids": [BOT2]}]},
            {"client_id": "client-b", "token_sha256": sha(TOKEN_B),
             "bots": [{"bot_id": BOT2, "username": "bot_two",
                       "bot_token": "222:fake-b", "owner_ids": [OWNER],
                       "partner_bot_ids": [BOT1]}]},
        ],
    }
    cfg.update(top)
    return cfg


def msg_update(update_id, user_id=OWNER, chat_id=OWNER, chat_type="private",
               text="hello", is_bot=False, **msg_extra):
    msg = {"message_id": update_id if isinstance(update_id, int) else 1,
           "date": NOW, "chat": {"id": chat_id, "type": chat_type},
           "from": {"id": user_id, "is_bot": is_bot}, "text": text}
    msg.update(msg_extra)
    return {"update_id": update_id, "message": msg}


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.batches = []
        self.error = None
        self.ack_delay = 0
        self.ack_error = None
        self.get_me = None

    def __call__(self, bot_token, method, params, timeout):
        self.calls.append((bot_token, method, params, timeout))
        if method == "getUpdates":
            if self.error is not None:
                raise self.error
            updates = self.batches.pop(0) if self.batches else []
            return {"ok": True, "result": updates}
        if method == "getMe":
            if isinstance(self.get_me, Exception):
                raise self.get_me
            return self.get_me or {"ok": True, "result": {
                "id": BOT1, "username": "bot_one"}}
        if method == "sendMessage":
            if self.ack_delay:
                time.sleep(self.ack_delay)
            if self.ack_error is not None:
                raise self.ack_error
            return {"ok": True, "result": {"message_id": 9000}}
        return {"ok": True, "result": True}


class ReviewTestCase(unittest.TestCase):
    instant_ack = False
    config_top = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.transport = FakeTransport()
        self.clock = [NOW]
        raw = raw_config(os.path.join(self.tmp.name, "gw.db"),
                         **self.config_top)
        if self.instant_ack:
            raw["clients"][0]["bots"][0]["instant_ack"] = True
        self.cfg = gateway.parse_config(raw)
        self.gw = gateway.Gateway(self.cfg, transport=self.transport,
                                  now_fn=lambda: self.clock[0])
        self.httpd = gateway.make_server(self.gw)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.05),
            daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.bot1 = self.cfg.bot(BOT1)
        self.bot2 = self.cfg.bot(BOT2)
        self.client_a = self.cfg.client("client-a")
        self.client_b = self.cfg.client("client-b")

    def tearDown(self):
        self.gw.close()
        self.tmp.cleanup()

    def http(self, method, path, body=None, token=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"content-type": "application/json",
                     **({"authorization": "Bearer " + token} if token else {})})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def sql(self, query, params=()):
        with self.gw.lock:
            cur = self.gw.db.execute(query, params)
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            self.gw.db.commit()
            return rows


class HttpHardeningTest(ReviewTestCase):
    def raw_request(self, payload):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(payload)
            data = b""
            while b"\r\n\r\n" not in data or len(data) < 200:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
                if b"content-length:" in data.lower():
                    head, _, body = data.partition(b"\r\n\r\n")
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            if len(body) >= int(line.split(b":")[1]):
                                return data
            return data

    def test_negative_and_garbage_content_length_400(self):  # item 1
        for bad in (b"-5", b"abc", b"+5", b"5.5"):
            data = self.raw_request(
                b"POST /api/claim HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer " + TOKEN_A.encode() + b"\r\n"
                b"Content-Length: " + bad + b"\r\n\r\n{}")
            self.assertIn(b" 400 ", data.split(b"\r\n")[0], bad)


    def test_error_response_then_next_request(self):  # item 19
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = json.dumps({"pad": "x" * 100})
        conn.request("POST", "/nope", body=body,
                     headers={"content-type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 404)
        resp.read()
        conn.request("GET", "/health")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertTrue(json.loads(resp.read())["ok"])
        conn.close()

    def test_integer_ranges_and_limit_zero(self):  # item 27
        for body in ({"limit": 0}, {"limit": 51}, {"limit": -1},
                     {"bot_id": 0}, {"bot_id": -3}):
            status, _ = self.http("POST", "/api/claim", body, TOKEN_A)
            self.assertEqual(status, 400, body)
        status, _ = self.http("POST", "/api/cleanup", {"days": 0}, TOKEN_A)
        self.assertEqual(status, 400)
        status, body = self.http("POST", "/api/claim", {"limit": 1}, TOKEN_A)
        self.assertEqual(status, 200)

    def test_status_endpoint_scoped(self):  # item 20
        self.gw.poll_once(self.bot1)
        status, body = self.http("GET", "/api/status", token=TOKEN_A)
        self.assertEqual(status, 200)
        self.assertEqual([b["bot_id"] for b in body["bots"]], [BOT1])
        self.assertEqual(body["bots"][0]["last_poll_at"], NOW)
        self.assertEqual(body["epoch"], self.gw.epoch)
        self.assertEqual(self.http("GET", "/api/status")[0], 401)


class ConfigReviewTest(unittest.TestCase):
    def bot(self, **kw):
        base = {"bot_id": 1, "username": "valid_bot", "bot_token": "x",
                "owner_ids": [1]}
        base.update(kw)
        return base

    def raw(self, clients, **top):
        cfg = {"clients": clients}
        cfg.update(top)
        return cfg

    def client(self, cid, token, bots):
        return {"client_id": cid, "token_sha256": sha(token), "bots": bots}

    def test_duplicate_token_hash_rejected(self):  # item 2
        raw = self.raw([
            self.client("a", "same", [self.bot()]),
            self.client("b", "same", [self.bot(bot_id=2,
                                                username="other_bot")])])
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(raw)


    def test_bool_fields_must_be_bool(self):  # item 17
        for kw in ({"strict_commands": "false"}, {"instant_ack": 1}):
            with self.assertRaises(gateway.ConfigError, msg=str(kw)):
                gateway.parse_config(self.raw([
                    self.client("a", "t", [self.bot(**kw)])]))
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(self.raw(
                [self.client("a", "t", [self.bot()])], verify_bots="yes"))
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(self.raw(
                [self.client("a", "t", [self.bot()])],
                bus_cross_client="no"))

    def test_role_lists_must_not_overlap(self):  # item 18
        for kw in ({"allowed_ids": [1]}, {"partner_bot_ids": [1]},
                   {"allowed_ids": [2], "partner_bot_ids": [2]}):
            with self.assertRaises(gateway.ConfigError, msg=str(kw)):
                gateway.parse_config(self.raw([
                    self.client("a", "t", [self.bot(**kw)])]))


class AdmissionReviewTest(ReviewTestCase):
    def group(self, text, **kw):
        return msg_update(1, chat_id=-100, chat_type="supergroup",
                          text=text, **kw)

    def test_substring_mention_not_directed(self):  # item 15
        # No entities: plain substring must not count any more.
        got = self.gw.ingest_update(self.bot1, self.group("@bot_one hi"))
        self.assertEqual(got["skipped"], "group_not_directed")
        # Entity slice longer than the username (mention of someone else
        # whose name starts with ours) must not count either.
        got = self.gw.ingest_update(self.bot1, self.group(
            "@bot_one2 hi",
            entities=[{"type": "mention", "offset": 0, "length": 9}]))
        self.assertEqual(got["skipped"], "group_not_directed")
        got = self.gw.ingest_update(self.bot1, self.group(
            "hi @bot_one",
            entities=[{"type": "mention", "offset": 3, "length": 8}]))
        self.assertEqual(got["inserted"], 1)

    def test_reply_username_alone_not_directed(self):  # item 15
        got = self.gw.ingest_update(self.bot1, self.group(
            "reply", reply_to_message={
                "from": {"id": 9999, "username": "bot_one",
                         "is_bot": True}}))
        self.assertEqual(got["skipped"], "group_not_directed")

    def test_sender_chat_anonymous(self):  # item 16
        upd = msg_update(1, chat_id=-100, chat_type="supergroup",
                         sender_chat={"id": -100, "type": "supergroup"})
        upd["message"].pop("from")
        got = self.gw.ingest_update(self.bot1, upd)
        self.assertEqual(got["skipped"],
                         "anonymous_sender_chat_unsupported")

    def test_allowed_updates_minimal(self):  # item 16
        self.assertEqual(sorted(gateway.ALLOWED_UPDATES),
                         ["callback_query", "edited_message", "message"])


class PollerReviewTest(ReviewTestCase):
    def test_malformed_result_does_not_advance(self):  # item 3
        self.transport.batches = []
        self.transport.error = None
        orig = self.transport.__call__

        def bad(token, method, params, timeout):
            return {"ok": True, "result": {"not": "a list"}}
        self.gw.transport = bad
        with self.assertRaises(gateway.TelegramError):
            self.gw.poll_once(self.bot1)
        self.assertEqual(self.gw.bot_offset(self.bot1), 0)
        self.gw.transport = orig
        self.transport.batches = [[msg_update(3)]]
        self.assertEqual(self.gw.poll_once(self.bot1), 1)

    def test_batch_without_valid_ids(self):  # item 3
        self.transport.batches = [[{"update_id": "x"}, {"nope": 1},
                                   msg_update(9)]]
        self.assertEqual(self.gw.poll_once(self.bot1), 3)
        self.assertEqual(self.gw.bot_offset(self.bot1), 10)
        self.transport.batches = [[{"update_id": None}]]
        self.assertEqual(self.gw.poll_once(self.bot1), 1)
        self.assertEqual(self.gw.bot_offset(self.bot1), 10)

    def test_update_id_reset_probe_and_requeue(self):  # item 9
        self.transport.batches = [[msg_update(1000)]]
        self.gw.poll_once(self.bot1)
        self.assertEqual(self.gw.bot_offset(self.bot1), 1001)
        # A week of silence: next poll probes with offset=0 and the
        # (reset) small update_id is accepted, offset moves backwards.
        self.clock[0] += 7 * 86400
        self.transport.batches = [[msg_update(5)]]
        self.gw.poll_once(self.bot1)
        get_updates = [c for c in self.transport.calls
                       if c[1] == "getUpdates"]
        self.assertEqual(get_updates[-1][2]["offset"], 0)
        self.assertEqual(self.gw.bot_offset(self.bot1), 6)
        # Same update_id as an old row but a message date >6 days
        # newer: treated as a new message, not a duplicate.
        fresh = msg_update(1000)
        fresh["message"]["date"] = self.clock[0]
        fresh["message"]["text"] = "after reset"
        got = self.gw.ingest_update(self.bot1, fresh)
        self.assertEqual(got["inserted"], 1)
        rows = self.gw.claim(self.client_a, 10, BOT1)["rows"]
        texts = [r["update"]["message"]["text"] for r in rows]
        self.assertIn("after reset", texts)

    def test_429_retry_after_backoff(self):  # item 26
        err = gateway.TelegramError(429, "slow down", retry_after=7)
        self.transport.error = err
        waits = []

        class Stop:
            def __init__(self):
                self.flag = False

            def is_set(self):
                return self.flag or bool(waits)

            def set(self):
                self.flag = True

            def wait(self, secs):
                waits.append(secs)
        self.gw.stop_event = Stop()
        self.gw.poll_loop(self.bot1)
        self.assertEqual(waits, [7])


class TransportReviewTest(unittest.TestCase):
    def fake_urlopen(self, body_bytes, status=200):
        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return lambda req, timeout=None: Resp(body_bytes)

    def test_retry_after_and_non_dict_body(self):  # item 26
        body = json.dumps({"ok": False, "error_code": 429,
                           "description": "slow",
                           "parameters": {"retry_after": 42}}).encode()
        with mock.patch.object(tg_transport.urllib.request, "urlopen",
                               self.fake_urlopen(body)):
            with self.assertRaises(gateway.TelegramError) as ctx:
                gateway.default_transport("t", "getUpdates", {}, 5)
        self.assertEqual(ctx.exception.retry_after, 42)
        with mock.patch.object(tg_transport.urllib.request, "urlopen",
                               self.fake_urlopen(b"[1,2]")):
            with self.assertRaises(gateway.TelegramError):
                gateway.default_transport("t", "getUpdates", {}, 5)


class QueueBusReviewTest(ReviewTestCase):
    def test_exhausted_attempts_failed_not_redelivered(self):  # item 8
        self.gw.ingest_update(self.bot1, msg_update(1))
        self.sql("UPDATE updates SET attempts=3 WHERE update_id=1")
        rows = self.gw.claim(self.client_a, 10, BOT1)["rows"]
        self.assertEqual(rows, [])
        self.assertEqual(self.sql(
            "SELECT status FROM updates WHERE update_id=1")[0]["status"],
            "failed")
        # bus side
        created = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1,
                                     "task")
        self.sql("UPDATE bot_tasks SET attempts=3 WHERE id=?",
                 (created["task_id"],))
        self.assertEqual(
            self.gw.bus_claim(self.client_b, BOT2, 5)["tasks"], [])
        self.assertFalse(self.gw.bus_claim_task(
            self.client_b, created["task_id"], BOT2)["ok"])
        self.assertEqual(self.sql(
            "SELECT status FROM bot_tasks WHERE id=?",
            (created["task_id"],))[0]["status"], "failed")

    def test_orchestration_reentry_and_lease_expiry(self):  # item 4
        first = self.gw.bus_claim_orchestration(self.client_a, -100, 42,
                                                BOT1)
        again = self.gw.bus_claim_orchestration(self.client_a, -100, 42,
                                                BOT1)
        self.assertTrue(first["primary"] and again["primary"])
        other = self.gw.bus_claim_orchestration(self.client_b, -100, 42,
                                                BOT2)
        self.assertFalse(other["primary"])
        self.clock[0] += gateway.STALE_SECS + 1
        takeover = self.gw.bus_claim_orchestration(self.client_b, -100,
                                                   42, BOT2)
        self.assertTrue(takeover["primary"])
        self.assertEqual(takeover["holder_bot_id"], BOT2)

    def test_origin_fields_round_trip(self):  # item 5
        status, created = self.http("POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": BOT2, "chat_id": -100,
            "task": "t", "origin_user_id": MEMBER,
            "origin_role": "member"}, TOKEN_A)
        self.assertTrue(created["ok"], created)
        claimed = self.gw.bus_claim(self.client_b, BOT2, 5)["tasks"]
        self.assertEqual(claimed[0]["origin_user_id"], MEMBER)
        self.assertEqual(claimed[0]["origin_role"], "member")
        listed = self.gw.bus_list(self.client_a, BOT1)["tasks"]
        self.assertEqual(listed[0]["origin_role"], "member")
        status, _ = self.http("POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": BOT2, "task": "t",
            "origin_role": "superuser"}, TOKEN_A)
        self.assertEqual(status, 400)

    def test_bus_ack_idempotent_list_limit_from_equals_to(self):  # 32
        created = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1,
                                     "t")
        claimed = self.gw.bus_claim(self.client_b, BOT2, 5)
        self.gw.bus_complete(self.client_b, created["task_id"],
                             claimed["claim_token"], "done")
        self.assertTrue(self.gw.bus_ack_report(
            self.client_a, created["task_id"])["ok"])
        first = self.sql("SELECT reported_at FROM bot_tasks WHERE id=?",
                         (created["task_id"],))[0]["reported_at"]
        self.clock[0] += 100
        self.assertTrue(self.gw.bus_ack_report(
            self.client_a, created["task_id"])["ok"])
        self.assertEqual(self.sql(
            "SELECT reported_at FROM bot_tasks WHERE id=?",
            (created["task_id"],))[0]["reported_at"], first)
        for i in range(3):
            self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1, f"t{i}")
        self.assertEqual(len(self.gw.bus_list(
            self.client_a, BOT1, "assigner", limit=2)["tasks"]), 2)
        same = self.gw.bus_create(self.client_a, BOT1, BOT1, -100, 1, "x")
        self.assertFalse(same["ok"])

    def test_peek_merged_bus_epoch_and_bot_filter(self):  # items 11/13/14
        self.gw.ingest_update(self.bot1, msg_update(1))
        self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1, "t")
        peek_a = self.gw.peek(self.client_a)
        self.assertEqual(peek_a["pending"], 1)
        self.assertEqual(peek_a["epoch"], self.gw.epoch)
        self.assertEqual(peek_a["bus"]["pending_tasks"], 0)
        peek_b = self.gw.peek(self.client_b, BOT2)
        self.assertEqual(peek_b["bus"]["pending_tasks"], 1)
        self.assertEqual(peek_b["pending"], 0)
        status, _ = self.http(
            "GET", f"/peek?client_id=client-a&bot_id={BOT2}")
        self.assertEqual(status, 403)
        status, _ = self.http("GET", "/peek?client_id=client-a&bot_id=x")
        self.assertEqual(status, 400)

    def test_cleanup_covers_bus_claims_and_field_limits(self):  # 23
        created = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1,
                                     "t")
        claimed = self.gw.bus_claim(self.client_b, BOT2, 5)
        self.gw.bus_complete(self.client_b, created["task_id"],
                             claimed["claim_token"], "done")
        self.gw.bus_claim_orchestration(self.client_a, -100, 42, BOT1)
        self.clock[0] += 8 * 86400
        result = self.gw.cleanup(self.client_a, 7)
        self.assertGreaterEqual(result["deleted_bot_tasks"], 1)
        self.assertGreaterEqual(result["deleted_bot_claims"], 1)
        status, _ = self.http("POST", "/api/allowlist", {
            "bot_id": BOT1, "user_id": 555, "role": "member",
            "note": "x" * 501}, TOKEN_A)
        self.assertEqual(status, 400)
        status, _ = self.http("POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": BOT2, "task": "x" * 8001},
            TOKEN_A)
        self.assertEqual(status, 400)


class CrossClientDisabledTest(ReviewTestCase):
    config_top = {"bus_cross_client": False}

    def test_cross_client_dispatch_rejected(self):  # item 5
        got = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1, "t")
        self.assertFalse(got["ok"])


class InstantAckRaceTest(ReviewTestCase):
    instant_ack = True

    def test_claim_waits_for_slow_ack(self):  # item 10
        self.transport.ack_delay = 0.6
        start = time.time()
        self.gw.ingest_update(self.bot1, msg_update(1))
        # ingest is not blocked by the slow ack
        self.assertLess(time.time() - start, 0.5)
        rows = self.gw.claim(self.client_a, 10, BOT1)["rows"]
        self.assertEqual(rows[0]["ack_message_id"], 9000)
        self.assertFalse(rows[0]["ack_pending"])

    def test_ack_failure_clears_pending(self):  # item 10
        self.transport.ack_error = gateway.TelegramError(500, "boom")
        self.gw.ingest_update(self.bot1, msg_update(1))
        rows = self.gw.claim(self.client_a, 10, BOT1)["rows"]
        self.assertIsNone(rows[0]["ack_message_id"])
        self.assertFalse(rows[0]["ack_pending"])


class VerifyBotsTest(ReviewTestCase):
    def test_get_me_mismatch_fails_closed(self):  # item 17
        self.transport.get_me = {"ok": True, "result": {
            "id": 9999, "username": "someone_else"}}
        with self.assertRaises(Exception):
            self.gw.verify_bots()

    def test_get_me_network_error_warns_only(self):  # item 17
        self.transport.get_me = gateway.TelegramError(0, "network error")
        self.gw.verify_bots()  # must not raise


class DbReviewTest(ReviewTestCase):
    def test_permissions_synchronous_epoch(self):  # 13/24
        db_path = self.cfg.db_path
        for suffix in ("", "-wal", "-shm"):
            path = db_path + suffix
            if os.path.exists(path):
                mode = stat.S_IMODE(os.stat(path).st_mode)
                self.assertEqual(mode, 0o600, path)
        with self.gw.lock:
            sync = self.gw.db.execute(
                "PRAGMA synchronous").fetchone()[0]
        self.assertEqual(sync, 2)  # FULL
        self.assertTrue(self.gw.epoch)


    def test_reconcile_and_orphan_rows_retained(self):  # item 25
        self.gw.ingest_update(self.bot1, msg_update(1))
        self.gw.ingest_update(self.bot2, msg_update(1))
        self.gw.close()
        # bot1 moves to client-b; bot2 disappears from config entirely
        raw = raw_config(self.cfg.db_path)
        raw["clients"] = [
            {"client_id": "client-a", "token_sha256": sha(TOKEN_A),
             "bots": [{"bot_id": 2001, "username": "new_bot",
                       "bot_token": "x", "owner_ids": [OWNER]}]},
            {"client_id": "client-b", "token_sha256": sha(TOKEN_B),
             "bots": [{"bot_id": BOT1, "username": "bot_one",
                       "bot_token": "x", "owner_ids": [OWNER]}]},
        ]
        cfg2 = gateway.parse_config(raw)
        gw2 = gateway.Gateway(cfg2, transport=FakeTransport(),
                              now_fn=lambda: NOW)
        try:
            rows = gw2.db.execute(
                "SELECT bot_id, client_id, status FROM updates "
                "ORDER BY bot_id").fetchall()
            by_bot = {r["bot_id"]: (r["client_id"], r["status"])
                      for r in rows}
            self.assertEqual(by_bot[BOT1], ("client-b", "pending"))
            # orphan bot2 row retained, not silently deleted
            self.assertIn(BOT2, by_bot)
            self.assertEqual(by_bot[BOT2][1], "pending")
            # epoch survives restart (same DB)
            self.assertEqual(gw2.epoch, self.gw.epoch)
        finally:
            gw2.close()
        # prevent tearDown double-close issues
        self.gw = gw2


class GatewayApiReviewTest(unittest.TestCase):
    def write_cfg(self, cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return path

    def test_load_cfg_url_rules(self):  # items 7/22/29
        bad = ["http://203.0.113.9:8787", "http://localhost.evil.com",
               "http://127.0.0.1.evil.com", "https://user@bridge.example.com",
               "https://bridge.example.com/?x=1",
               "https://bridge.example.com/#frag", "ftp://x.example",
               "https://bridge.example.com:badport"]
        for url in bad:
            path = self.write_cfg({"gateway_base_url": url,
                                   "client_id": "c"})
            with self.assertRaises(SystemExit, msg=url):
                gateway_api.load_cfg(path)
        for url in ("http://127.0.0.1:8787/", "http://localhost:8787",
                    "http://[::1]:8787", "https://bridge.example.com///"):
            path = self.write_cfg({"gateway_base_url": url,
                                   "client_id": "c"})
            cfg = gateway_api.load_cfg(path)
            self.assertFalse(cfg["gateway_base_url"].endswith("/"), url)

    def serve_once(self, handler):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def test_redirect_refused_and_auth_not_forwarded(self):  # item 7
        hits = []

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append((self.path,
                             self.headers.get("authorization")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/target")
                    self.end_headers()
                else:
                    body = b'{"ok": true}'
                    self.send_response(200)
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *a):
                pass
        base = self.serve_once(Redirector)
        cfg = {"gateway_base_url": base, "client_id": "c"}
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_BRIDGE_CLIENT_TOKEN": "sekrit"}):
            with self.assertRaises(SystemExit):
                gateway_api.request(cfg, "GET", "/start")
        self.assertEqual([h[0] for h in hits], ["/start"])

    def test_non_dict_response_rejected(self):  # item 7
        class Weird(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"[1,2,3]"
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        base = self.serve_once(Weird)
        cfg = {"gateway_base_url": base, "client_id": "c"}
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_BRIDGE_CLIENT_TOKEN": "t"}):
            with self.assertRaises(SystemExit):
                gateway_api.request(cfg, "GET", "/list")


class DoctorReviewTest(ReviewTestCase):
    def doctor_cfg(self):
        return {**{"gateway_base_url": self.base, "client_id": "client-a",
                   "bot_id": BOT1, "bot_username": "bot_one",
                   "owner_ids": [OWNER]},
                "client_token_file": self._token_file()}

    def _token_file(self):
        path = os.path.join(self.tmp.name, "tok")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(TOKEN_A)
        return path

    def good_tg(self, method):
        return {"ok": True, "result": {"id": BOT1, "username": "bot_one"}}

    def test_doctor_get_me_mismatch_and_garbage(self):  # items 17/20
        self.gw.poll_once(self.bot1)
        checks = doctor.run_checks(
            self.doctor_cfg(),
            tg_call=lambda m: {"ok": True, "result": {
                "id": 9999, "username": "other_bot"}},
            now=NOW)
        by_name = {n: ok for n, ok, _ in checks}
        self.assertFalse(by_name["telegram/getMe"])
        # garbage config: FAILs, no traceback
        for garbage in (None, "x", 42, {"gateway_base_url": 5},
                        {"owner_ids": "nope", "bot_id": "x"}):
            checks = doctor.run_checks(garbage, tg_call=self.good_tg,
                                       now=NOW)
            self.assertFalse(all(ok for _, ok, _ in checks))

    def test_doctor_poller_stale_and_409(self):  # item 20
        # never polled
        checks = doctor.run_checks(self.doctor_cfg(), tg_call=self.good_tg,
                                   now=NOW)
        by_name = {n: (ok, d) for n, ok, d in checks}
        self.assertFalse(by_name["gateway/poller"][0])
        self.gw.poll_once(self.bot1)
        checks = doctor.run_checks(self.doctor_cfg(), tg_call=self.good_tg,
                                   now=NOW + 10000)
        by_name = {n: ok for n, ok, _ in checks}
        self.assertFalse(by_name["gateway/poller"])
        self.sql("UPDATE bot_state SET last_poll_at=?, "
                 "last_error='telegram api error 409: Conflict' "
                 "WHERE bot_id=?", (NOW, BOT1))
        checks = doctor.run_checks(self.doctor_cfg(), tg_call=self.good_tg,
                                   now=NOW)
        by_name = {n: ok for n, ok, _ in checks}
        self.assertFalse(by_name["gateway/poller"])


class HookReviewTest(unittest.TestCase):
    """Run hook/telegram-queue.sh against a fake curl + hook runtime."""

    def run_hook(self, peek, state=None, bridge_name="default",
                 base="https://bridge.example.com/", dry=False):
        tmp = tempfile.mkdtemp()
        home = os.path.join(tmp, "home")
        bindir = os.path.join(tmp, "bin")
        os.makedirs(os.path.join(home, "hooks", "state"))
        os.makedirs(bindir)
        cfg = {"gateway_base_url": base, "client_id": "c1",
               "bot_id": BOT1}
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        peek_path = os.path.join(tmp, "peek.json")
        with open(peek_path, "w", encoding="utf-8") as fh:
            json.dump(peek, fh)
        curl_log = os.path.join(tmp, "curl.log")
        with open(os.path.join(bindir, "curl"), "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "$CURL_LOG"\n'
                     'cat "$PEEK_JSON"\n')
        os.chmod(os.path.join(bindir, "curl"), 0o755)
        runtime = os.path.join(tmp, "runtime.sh")
        with open(runtime, "w") as fh:
            fh.write('log() { :; }\n'
                     'silent() { echo "SILENT $1"; }\n'
                     'wake() { echo "WAKE $1"; }\n')
        state_path = os.path.join(
            home, "hooks", "state", f"telegram-queue-{bridge_name}.json")
        if state is not None:
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
        env = {**os.environ, "HOME": home,
               "PATH": bindir + ":" + os.environ["PATH"],
               "HATCH_HOOK_RUNTIME": runtime,
               "TELEGRAM_BRIDGE_CONFIG": cfg_path,
               "TELEGRAM_BRIDGE_NAME": bridge_name,
               "PEEK_JSON": peek_path, "CURL_LOG": curl_log,
               "HATCH_HOOK_DRY_RUN": "1" if dry else "0"}
        proc = subprocess.run(
            ["bash", os.path.join(ROOT, "hook", "telegram-queue.sh")],
            capture_output=True, text=True, env=env, timeout=20)
        curl_args = ""
        if os.path.exists(curl_log):
            with open(curl_log) as fh:
                curl_args = fh.read()
        new_state = None
        if os.path.exists(state_path):
            with open(state_path) as fh:
                new_state = json.load(fh)
        return proc, curl_args, new_state

    def peek(self, **kw):
        base = {"ok": True, "pending": 0, "stale_processing": 0,
                "max_seq": 0, "oldest_received_at": None, "epoch": "e1",
                "bus": {"pending_tasks": 0, "stale_tasks": 0,
                        "done_unreported": 0, "max_task_id": 0}}
        base.update(kw)
        return base

    def test_single_curl_bot_filter_and_bus_dedupe(self):  # items 11/14
        peek = self.peek(bus={"pending_tasks": 1, "stale_tasks": 0,
                              "done_unreported": 0, "max_task_id": 5})
        proc, curl_args, state = self.run_hook(peek)
        self.assertIn("WAKE", proc.stdout, proc.stderr)
        self.assertEqual(curl_args.count("/peek"), 1)
        self.assertNotIn("bus-peek", curl_args)
        self.assertIn("bot_id=1001", curl_args)
        self.assertIn("--max-time 3", curl_args)
        # same task again: no repeat wake
        proc, _, _ = self.run_hook(peek, state=state)
        self.assertIn("SILENT", proc.stdout, proc.stderr)

    def test_epoch_change_wake(self):  # item 13
        state = {"last_waked_max": 50, "last_waked_task_id": 0,
                 "last_wake_at": int(time.time()), "epoch": "old"}
        peek = self.peek(pending=1, max_seq=3, epoch="new")
        proc, _, _ = self.run_hook(peek, state=state)
        self.assertIn("WAKE", proc.stdout, proc.stderr)

    def test_bad_bridge_name_and_localhost_noproxy(self):  # item 29
        proc, curl_args, _ = self.run_hook(
            self.peek(), bridge_name="../evil")
        self.assertIn("SILENT", proc.stdout, proc.stderr)
        self.assertEqual(curl_args, "")
        proc, curl_args, _ = self.run_hook(
            self.peek(), base="http://127.0.0.1:8787/")
        self.assertIn("--noproxy", curl_args)
        self.assertIn("http://127.0.0.1:8787/peek", curl_args)
        self.assertNotIn("//peek", curl_args)


class DocsDeployReviewTest(unittest.TestCase):
    def read(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_hook_prompt_loop_origin_edited(self):  # items 5/12/16
        prompt = self.read("hook/hook-prompt.md")
        for needle in ("origin", "edited_message", "sender_chat",
                       "ack_pending"):
            self.assertIn(needle, prompt)
        self.assertNotIn("my_chat_member", prompt)

    def test_caddy_and_systemd_limits(self):  # items 1/6/33
        caddy = self.read("vps/Caddyfile.example")
        self.assertIn("max_size", caddy)
        self.assertIn("timeout", caddy)
        unit = self.read("vps/systemd/muse-telegram-gateway.service")
        for needle in ("StartLimit", "MemoryMax", "TasksMax",
                       "TimeoutStopSec"):
            self.assertIn(needle, unit)

    def test_docs_trust_backup_orphan(self):  # items 5/9/16/24/25
        docs = self.read("docs/vps.md")
        for needle in ("bus_cross_client", "origin_role", "sender_chat",
                       ".backup", "VACUUM INTO", "orphan"):
            self.assertIn(needle, docs)



class BackgroundCleanupAndCliTest(ReviewTestCase):
    def test_background_cleanup_thread_runs(self):  # item 23
        from muse_telegram_gateway import gateway as gw_mod
        self.gw.ingest_update(self.bot1, msg_update(1))
        claimed = self.gw.claim(self.client_a, 10, BOT1)
        self.gw.done(self.client_a, 1, claimed["claim_token"], BOT1)
        self.clock[0] += 8 * 86400
        with mock.patch.object(gw_mod, "CLEANUP_INTERVAL_SECS", 0.05):
            thread = self.gw.start_cleanup_thread()
            deadline = time.time() + 5
            while time.time() < deadline:
                if not self.sql("SELECT seq FROM updates"):
                    break
                time.sleep(0.05)
        self.assertEqual(self.sql("SELECT seq FROM updates"), [])
        self.assertTrue(thread.is_alive())

    def test_bus_cli_origin_and_limit(self):  # items 5/32
        cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"gateway_base_url": self.base,
                       "client_id": "client-a", "bot_id": BOT1}, fh)
        calls = []
        orig = bus_cli.gateway_api.request
        bus_cli.gateway_api.request = (
            lambda cfg, method, path, body=None, **kw:
            calls.append((path, body)) or {"ok": True})
        try:
            import contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                bus_cli.main(["--config", cfg_path, "create",
                              "--from-bot", str(BOT1), "--to-bot", str(BOT2),
                              "--task", "t", "--origin-user-id", str(MEMBER),
                              "--origin-role", "member"])
                bus_cli.main(["--config", cfg_path, "list",
                              "--bot-id", str(BOT1), "--limit", "7"])
            self.assertEqual(calls[0][1]["origin_user_id"], MEMBER)
            self.assertEqual(calls[0][1]["origin_role"], "member")
            self.assertEqual(calls[1][1]["limit"], 7)
        finally:
            bus_cli.gateway_api.request = orig


class SigtermTest(unittest.TestCase):
    def test_main_sigterm_graceful(self):  # item 20
        tmp = tempfile.mkdtemp()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        raw = raw_config(os.path.join(tmp, "gw.db"), verify_bots=False)
        raw["listen"] = {"host": "127.0.0.1", "port": port}
        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        env = {**os.environ,
               "PYTHONPATH": os.path.join(ROOT, "src"),
               "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}
        proc = subprocess.Popen(
            [sys.executable, "-m", "muse_telegram_gateway.gateway",
             "--config", cfg_path],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env)
        try:
            deadline = time.time() + 15
            ok = False
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/health",
                            timeout=2) as resp:
                        ok = json.loads(resp.read()).get("ok") is True
                    break
                except Exception:
                    time.sleep(0.2)
            self.assertTrue(ok, "gateway did not come up")
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, out)
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
