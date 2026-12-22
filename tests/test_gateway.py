"""Tests for the VPS gateway (src/muse_telegram_gateway) and the Muse-side
HTTP clients (tools/queue.py, tools/bus.py, tools/doctor.py).

Everything runs in-process: the gateway binds an ephemeral localhost
port with a temp SQLite DB, and Telegram is a fake transport. No
network, no real tokens.
"""
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import muse_telegram_gateway as gateway
gateway_api = load("gateway_api_gw", "tools/gateway_api.py")
queue = load("queue_gw", "tools/queue.py")
bus = load("bus_gw", "tools/bus.py")
doctor = load("doctor_gw", "tools/doctor.py")

OWNER, MEMBER, STRANGER = 111, 222, 333
BOT1, BOT2 = 1001, 1002
TOKEN_A, TOKEN_B = "client-a-token", "client-b-token"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def make_config(db_path, instant_ack=False, strict=False):
    return gateway.parse_config({
        "listen": {"host": "127.0.0.1", "port": 0},
        "db_path": db_path,
        "clients": [
            {"client_id": "client-a", "token_sha256": sha(TOKEN_A),
             "bots": [{"bot_id": BOT1, "username": "bot_one",
                       "bot_token": "111:fake-a", "owner_ids": [OWNER],
                       "allowed_ids": [MEMBER], "partner_bot_ids": [BOT2],
                       "strict_commands": strict,
                       "instant_ack": instant_ack}]},
            {"client_id": "client-b", "token_sha256": sha(TOKEN_B),
             "bots": [{"bot_id": BOT2, "username": "bot_two",
                       "bot_token": "222:fake-b", "owner_ids": [OWNER],
                       "partner_bot_ids": [BOT1]}]},
        ],
    })


def msg_update(update_id, user_id=OWNER, chat_id=OWNER, chat_type="private",
               text="hello", is_bot=False, **msg_extra):
    msg = {"message_id": update_id, "chat": {"id": chat_id, "type": chat_type},
           "from": {"id": user_id, "is_bot": is_bot}, "text": text}
    msg.update(msg_extra)
    return {"update_id": update_id, "message": msg}


class FakeTransport:
    """Records Bot API calls; getUpdates returns queued batches."""

    def __init__(self):
        self.calls = []
        self.batches = []          # list of update lists, one per poll
        self.error = None          # exception to raise on getUpdates
        self.ack_message_id = 9000

    def __call__(self, bot_token, method, params, timeout):
        self.calls.append((bot_token, method, params))
        if method == "getUpdates":
            if self.error is not None:
                raise self.error
            updates = self.batches.pop(0) if self.batches else []
            return {"ok": True, "result": updates}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": self.ack_message_id}}
        return {"ok": True, "result": True}


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.transport = FakeTransport()
        self.clock = [1_700_000_000]
        cfg = make_config(os.path.join(self.tmp.name, "gw.db"),
                          instant_ack=getattr(self, "instant_ack", False),
                          strict=getattr(self, "strict", False))
        self.gw = gateway.Gateway(cfg, transport=self.transport,
                                  now_fn=lambda: self.clock[0])
        self.httpd = gateway.make_server(self.gw)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=0.05),
                                       daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.bot1 = cfg.bot(BOT1)
        self.bot2 = cfg.bot(BOT2)
        self.client_a = cfg.client("client-a")
        self.client_b = cfg.client("client-b")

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

    def client_cfg(self, client_id="client-a", token=TOKEN_A, bot_id=BOT1):
        # Per-client token file: two client configs must coexist in one
        # test without the env var clobbering each other.
        path = os.path.join(self.tmp.name, f"token-{client_id}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(token)
        return {"gateway_base_url": self.base, "client_id": client_id,
                "bot_id": bot_id, "client_token_file": path}


class ConfigTest(unittest.TestCase):
    def test_valid_config(self):
        cfg = make_config("/tmp/x.db")
        self.assertEqual([c.client_id for c in cfg.clients],
                         ["client-a", "client-b"])
        self.assertEqual(cfg.bot(BOT2).client_id, "client-b")

    def test_fail_closed_without_owner(self):
        raw = {"clients": [{"client_id": "c", "token_sha256": sha("t"),
                            "bots": [{"bot_id": 1, "username": "b",
                                      "bot_token": "x", "owner_ids": []}]}]}
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(raw)

    def test_duplicate_bot_and_client_rejected(self):
        bot = {"bot_id": 1, "username": "b", "bot_token": "x",
               "owner_ids": [1]}
        dup_bot = {"clients": [
            {"client_id": "a", "token_sha256": sha("t"), "bots": [bot]},
            {"client_id": "b", "token_sha256": sha("t"), "bots": [bot]}]}
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(dup_bot)
        dup_client = {"clients": [
            {"client_id": "a", "token_sha256": sha("t"), "bots": [bot]},
            {"client_id": "a", "token_sha256": sha("t"),
             "bots": [dict(bot, bot_id=2)]}]}
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(dup_client)

    def test_unknown_and_legacy_keys_rejected(self):
        bot = {"bot_id": 1, "username": "b", "bot_token": "x",
               "owner_ids": [1]}
        client = {"client_id": "c", "token_sha256": sha("t"), "bots": [bot]}
        for raw in ({"clients": [client], "worker_base_url": "https://x"},
                    {"clients": [dict(client, d1_id="x")]},
                    {"clients": [dict(client, bots=[dict(bot, bus_d1_id="x")])]},
                    {"listen": {"host": "127.0.0.1", "account_id": "x"},
                     "clients": [client]}):
            with self.assertRaises(gateway.ConfigError, msg=str(raw)):
                gateway.parse_config(raw)

    def test_bad_token_hash_rejected(self):
        raw = {"clients": [{"client_id": "c", "token_sha256": "plaintext",
                            "bots": [{"bot_id": 1, "username": "b",
                                      "bot_token": "x", "owner_ids": [1]}]}]}
        with self.assertRaises(gateway.ConfigError):
            gateway.parse_config(raw)


class AdmissionTest(GatewayTestCase):
    def ingest(self, update, bot=None):
        return self.gw.ingest_update(bot or self.bot1, update)

    def test_owner_and_member_private_admitted(self):
        self.assertEqual(self.ingest(msg_update(1))["inserted"], 1)
        self.assertEqual(self.ingest(msg_update(2, MEMBER, MEMBER))["inserted"], 1)

    def test_stranger_private_dropped(self):
        got = self.ingest(msg_update(1, STRANGER, STRANGER))
        self.assertEqual(got, {"inserted": 0, "skipped": "not_whitelisted"})

    def test_group_needs_directed_and_whitelisted(self):
        group = dict(chat_id=-100, chat_type="supergroup")
        self.assertEqual(self.ingest(msg_update(1, text="hi all", **group))["skipped"],
                         "group_not_directed")
        mention = [{"type": "mention", "offset": 0, "length": 8}]
        self.assertEqual(self.ingest(msg_update(
            2, text="@bot_one hi", entities=mention, **group))["inserted"], 1)
        self.assertEqual(self.ingest(msg_update(
            3, STRANGER, text="@bot_one hi", entities=mention,
            **group))["skipped"], "not_whitelisted")
        self.assertEqual(self.ingest(msg_update(
            4, text="reply", reply_to_message={
                "from": {"id": BOT1, "is_bot": True}}, **group))["inserted"], 1)
        self.assertEqual(self.ingest(msg_update(
            5, text="/status@bot_one",
            entities=[{"type": "bot_command", "offset": 0, "length": 15}],
            **group))["inserted"], 1)
        # bare command counts when strict_commands is off
        self.assertEqual(self.ingest(msg_update(
            6, text="/status",
            entities=[{"type": "bot_command", "offset": 0, "length": 7}],
            **group))["inserted"], 1)

    def test_mention_after_emoji_utf16_offsets(self):
        # Entity offsets are UTF-16 units: "😀 " is 3 units, so the
        # mention starts at offset 3, not Python index 2.
        got = self.ingest(msg_update(
            1, chat_id=-100, chat_type="group", text="😀 @bot_one hi",
            entities=[{"type": "mention", "offset": 3, "length": 8}]))
        self.assertEqual(got["inserted"], 1)

    def test_callback_owner_only(self):
        def cb(uid, user):
            return {"update_id": uid, "callback_query": {
                "id": "c", "from": {"id": user, "is_bot": False},
                "message": {"message_id": 1,
                            "chat": {"id": OWNER, "type": "private"},
                            "from": {"id": BOT1, "is_bot": True}}}}
        self.assertEqual(self.ingest(cb(1, OWNER))["inserted"], 1)
        self.assertEqual(self.ingest(cb(2, MEMBER))["skipped"],
                         "non_owner_callback")

    def test_bot_to_bot_whitelist_and_directed(self):
        group = dict(chat_id=-100, chat_type="supergroup", is_bot=True)
        self.assertEqual(self.ingest(msg_update(
            1, BOT2, text="/task@bot_one #1 do it",
            entities=[{"type": "bot_command", "offset": 0, "length": 13}],
            **group))["inserted"], 1)
        self.assertEqual(self.ingest(msg_update(
            2, BOT2, text="chatter", **group))["skipped"], "bot_not_directed")
        self.assertEqual(self.ingest(msg_update(
            3, 9999, text="/task@bot_one x", **group))["skipped"],
            "bot_not_whitelisted")

    def test_non_message_and_channel_dropped(self):
        self.assertEqual(self.ingest({"update_id": 1, "my_chat_member": {
            "chat": {"id": 1, "type": "private"},
            "from": {"id": OWNER}}})["skipped"], "non_message_update")
        self.assertEqual(self.ingest({"update_id": 2, "channel_post": {
            "message_id": 1, "chat": {"id": -1, "type": "channel"},
            "text": "post"}})["skipped"], "non_message_update")

    def test_dedupe_same_update(self):
        self.assertEqual(self.ingest(msg_update(7))["inserted"], 1)
        self.assertEqual(self.ingest(msg_update(7))["inserted"], 0)
        # same update_id on another bot is a different row
        self.assertEqual(self.gw.ingest_update(self.bot2, msg_update(7))["inserted"], 1)


class StrictCommandsTest(GatewayTestCase):
    strict = True

    def test_bare_command_not_directed(self):
        got = self.gw.ingest_update(self.bot1, msg_update(
            1, chat_id=-100, chat_type="group", text="/status",
            entities=[{"type": "bot_command", "offset": 0, "length": 7}]))
        self.assertEqual(got["skipped"], "group_not_directed")


class InstantAckTest(GatewayTestCase):
    instant_ack = True

    def test_ack_once_and_recorded(self):
        self.gw.ingest_update(self.bot1, msg_update(1))
        self.gw.ingest_update(self.bot1, msg_update(1))  # replay: no 2nd ack
        sends = [c for c in self.transport.calls if c[1] == "sendMessage"]
        self.assertEqual(len(sends), 1)
        rows = queue.claim(self.client_cfg(), 10)["rows"]
        self.assertEqual(rows[0]["ack_message_id"], 9000)

    def test_ack_failure_does_not_block_queueing(self):
        def boom(token, method, params, timeout):
            raise gateway.TelegramError(500, "boom")
        self.gw.transport = boom
        self.assertEqual(self.gw.ingest_update(self.bot1, msg_update(2))["inserted"], 1)


class PollerTest(GatewayTestCase):
    def test_poll_ingests_and_advances_offset(self):
        self.transport.batches = [[msg_update(10), msg_update(11, STRANGER, STRANGER)],
                                  [msg_update(12)]]
        self.assertEqual(self.gw.poll_once(self.bot1), 2)
        self.assertEqual(self.gw.bot_offset(self.bot1), 12)
        call = self.transport.calls[-1]
        self.assertEqual(call[2]["offset"], 0)
        self.assertIn("callback_query", call[2]["allowed_updates"])
        self.assertEqual(self.gw.poll_once(self.bot1), 1)
        self.assertEqual(self.transport.calls[-1][2]["offset"], 12)
        self.assertEqual(self.gw.bot_offset(self.bot1), 13)
        # only whitelisted rows queued
        self.assertEqual(self.gw.peek(self.client_a)["pending"], 2)

    def test_poison_update_isolated_and_offset_advances(self):
        # One exploding update must not block the batch or the offset:
        # it is logged and skipped, the rest still queue.
        self.transport.batches = [[msg_update(20), msg_update(21),
                                   msg_update(22)]]
        real_ingest = self.gw.ingest_update

        def flaky(bot, update):
            if update["update_id"] == 21:
                raise RuntimeError("db exploded")
            return real_ingest(bot, update)
        self.gw.ingest_update = flaky
        self.assertEqual(self.gw.poll_once(self.bot1), 3)
        self.assertEqual(self.gw.peek(self.client_a)["pending"], 2)
        self.assertEqual(self.gw.bot_offset(self.bot1), 23)

    def test_409_recorded(self):
        self.transport.error = gateway.TelegramError(
            409, "Conflict: can't use getUpdates method while webhook is active")
        with self.assertRaises(gateway.TelegramError):
            self.gw.poll_once(self.bot1)


class HttpApiTest(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.gw.ingest_update(self.bot1, msg_update(1))
        self.gw.ingest_update(self.bot1, msg_update(2))
        self.gw.ingest_update(self.bot2, msg_update(1))

    def test_health_and_peek_counts_only(self):
        status, body = self.http("GET", "/health")
        self.assertEqual((status, body), (200, {"ok": True}))
        status, body = self.http("GET", "/peek?client_id=client-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["pending"], 2)
        self.assertNotIn("payload", json.dumps(body))
        # max_seq grows when new work arrives for this client; seq
        # is monotonic across all of its bots (per-bot update_id
        # is not).
        _, body_b = self.http("GET", "/peek?client_id=client-b")
        self.assertEqual(body_b["pending"], 1)
        self.gw.ingest_update(self.bot1, msg_update(3))
        _, body2 = self.http("GET", "/peek?client_id=client-a")
        self.assertGreater(body2["max_seq"], body["max_seq"])
        self.assertEqual(self.http("GET", "/peek")[0], 400)
        self.assertEqual(self.http("GET", "/peek?client_id=nope")[0], 404)

    def test_auth_required_and_wrong_token_rejected(self):
        self.assertEqual(self.http("POST", "/api/claim", {})[0], 401)
        self.assertEqual(self.http("POST", "/api/claim", {}, token="wrong")[0], 401)
        self.assertEqual(self.http("GET", "/api/stats")[0], 401)

    def test_claim_isolation_between_clients(self):
        _, got_a = self.http("POST", "/api/claim", {"limit": 10}, TOKEN_A)
        self.assertEqual([r["bot_id"] for r in got_a["rows"]], [BOT1, BOT1])
        # rows carry the parsed update object, not a JSON string
        self.assertEqual(got_a["rows"][0]["update"]["update_id"], 1)
        self.assertNotIn("payload", got_a["rows"][0])
        _, got_b = self.http("POST", "/api/claim", {"limit": 10}, TOKEN_B)
        self.assertEqual([r["bot_id"] for r in got_b["rows"]], [BOT2])
        # A cannot finish B's row even knowing update_id + a token
        _, forged = self.http("POST", "/api/done", {
            "update_id": 1, "bot_id": BOT2,
            "claim_token": got_b["claim_token"]}, TOKEN_A)
        self.assertFalse(forged["ok"])
        # A claiming with B's bot_id is forbidden outright
        status, _ = self.http("POST", "/api/claim", {"bot_id": BOT2}, TOKEN_A)
        self.assertEqual(status, 403)

    def test_claim_lease_expiry_and_fail_retry_cap(self):
        cfg = self.client_cfg()
        first = queue.claim(cfg, 1)
        self.assertEqual(len(first["rows"]), 1)
        # fresh claim is not re-claimable
        second = queue.claim(cfg, 10)
        self.assertEqual([r["update_id"] for r in second["rows"]], [2])
        # after the 10-minute lease the first row is reclaimable
        self.clock[0] += gateway.STALE_SECS + 1
        third = queue.claim(cfg, 10)
        self.assertIn(1, [r["update_id"] for r in third["rows"]])
        # old token no longer owns it
        status, body = self.http("POST", "/api/done", {
            "update_id": 1, "bot_id": BOT1,
            "claim_token": first["claim_token"]}, TOKEN_A)
        self.assertFalse(body["ok"])
        # fail cycles back to pending, then 'failed' at the attempt cap
        # (row 1 is already on attempt 2 after the stale reclaim)
        token = third["claim_token"]
        for _ in range(2):
            _, body = self.http("POST", "/api/fail", {
                "update_id": 1, "bot_id": BOT1, "claim_token": token,
                "error": "boom"}, TOKEN_A)
            self.assertTrue(body["ok"])
            token = queue.claim(cfg, 10)["claim_token"]
        _, stats = self.http("GET", "/api/stats", token=TOKEN_A)
        by_status = {s["status"]: s["n"] for s in stats["stats"]}
        self.assertEqual(by_status.get("failed"), 1)

    def test_touch_refreshes_lease(self):
        cfg = self.client_cfg()
        claimed = queue.claim(cfg, 1)
        self.clock[0] += 500
        _, body = self.http("POST", "/api/touch", {
            "claim_token": claimed["claim_token"], "update_id": 1,
            "bot_id": BOT1}, TOKEN_A)
        self.assertTrue(body["ok"])
        self.clock[0] += 500  # 1000s since claim, 500s since touch
        rows = queue.claim(cfg, 10)["rows"]
        self.assertNotIn(1, [r["update_id"] for r in rows])

    def test_allowlist_flow_and_isolation(self):
        status, _ = self.http("POST", "/api/allowlist", {
            "bot_id": BOT2, "user_id": 555, "role": "member"}, TOKEN_A)
        self.assertEqual(status, 403)
        # bot_id is required (never implied, even for single-bot clients)
        status, _ = self.http("POST", "/api/allowlist", {
            "user_id": 555, "role": "member"}, TOKEN_A)
        self.assertEqual(status, 400)
        _, body = self.http("POST", "/api/allowlist", {
            "bot_id": BOT1, "user_id": 555, "role": "member",
            "note": "friend"}, TOKEN_A)
        self.assertTrue(body["ok"])
        _, body = self.http("GET", f"/api/allowlist?bot_id={BOT1}",
                            token=TOKEN_A)
        self.assertEqual([r["user_id"] for r in body["allowlist"]], [555])
        # newly allowed user is admitted immediately
        self.assertEqual(self.gw.ingest_update(
            self.bot1, msg_update(50, 555, 555))["inserted"], 1)
        _, body = self.http("POST", "/api/allowlist/remove",
                            {"bot_id": BOT1, "user_id": 555}, TOKEN_A)
        self.assertTrue(body["ok"])
        self.assertEqual(self.gw.ingest_update(
            self.bot1, msg_update(51, 555, 555))["skipped"], "not_whitelisted")

    def test_body_size_limit(self):
        status, body = self.http("POST", "/api/claim",
                                 {"pad": "x" * (gateway.MAX_BODY_BYTES + 1)},
                                 TOKEN_A)
        self.assertEqual(status, 413)

    def test_cleanup(self):
        cfg = self.client_cfg()
        claimed = queue.claim(cfg, 10)
        for row in claimed["rows"]:
            self.http("POST", "/api/done", {
                "update_id": row["update_id"], "bot_id": BOT1,
                "claim_token": claimed["claim_token"]}, TOKEN_A)
        self.clock[0] += 8 * 86400
        _, body = self.http("POST", "/api/cleanup", {"days": 7}, TOKEN_A)
        self.assertEqual(body["deleted_done"], 2)


class BusApiTest(GatewayTestCase):
    def test_dispatch_claim_complete_report(self):
        cfg_a = self.client_cfg()
        cfg_b = self.client_cfg("client-b", TOKEN_B, BOT2)
        created = gateway_api.request(cfg_a, "POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": BOT2, "chat_id": -100,
            "reply_to": 7, "task": "做报表"})
        self.assertTrue(created["ok"])
        # B sees it in merged peek bus counts; A does not
        _, peek_b = self.http("GET", "/peek?client_id=client-b")
        self.assertEqual(peek_b["bus"]["pending_tasks"], 1)
        claimed = bus.claim(cfg_b, BOT2, 5)
        self.assertEqual(len(claimed["tasks"]), 1)
        done = gateway_api.request(cfg_b, "POST", "/api/bus/complete", {
            "task_id": created["task_id"],
            "claim_token": claimed["claim_token"], "result": "报表已生成"})
        self.assertTrue(done["ok"])
        _, peek_a = self.http("GET", "/peek?client_id=client-a")
        self.assertEqual(peek_a["bus"]["done_unreported"], 1)
        acked = gateway_api.request(cfg_a, "POST", "/api/bus/ack-report",
                                    {"task_id": created["task_id"]})
        self.assertTrue(acked["ok"])
        _, peek_a = self.http("GET", "/peek?client_id=client-a")
        self.assertEqual(peek_a["bus"]["done_unreported"], 0)

    def test_bus_ownership_enforced(self):
        # A cannot create from B's bot, claim B's tasks, or complete them
        status, _ = self.http("POST", "/api/bus/create", {
            "from_bot": BOT2, "to_bot": BOT1, "task": "x"}, TOKEN_A)
        self.assertEqual(status, 403)
        status, _ = self.http("POST", "/api/bus/claim",
                              {"bot_id": BOT2}, TOKEN_A)
        self.assertEqual(status, 403)
        status, _ = self.http("POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": 424242, "task": "x"}, TOKEN_A)
        self.assertEqual(status, 400)  # unknown target bot

    def test_orchestration_single_winner_shared(self):
        cfg_a = self.client_cfg()
        cfg_b = self.client_cfg("client-b", TOKEN_B, BOT2)
        won = bus.claim_orchestration(cfg_a, -100, 42, BOT1)
        lost = bus.claim_orchestration(cfg_b, -100, 42, BOT2)
        self.assertTrue(won["primary"] and won["shared"])
        self.assertFalse(lost["primary"])
        self.assertEqual(lost["holder_bot_id"], BOT1)

    def test_claim_task_only_target_bot(self):
        cfg_a = self.client_cfg()
        created = gateway_api.request(cfg_a, "POST", "/api/bus/create", {
            "from_bot": BOT1, "to_bot": BOT2, "task": "x"})
        _, steal = self.http("POST", "/api/bus/claim-task", {
            "task_id": created["task_id"], "bot_id": BOT1}, TOKEN_A)
        self.assertFalse(steal["ok"])
        _, legit = self.http("POST", "/api/bus/claim-task", {
            "task_id": created["task_id"], "bot_id": BOT2}, TOKEN_B)
        self.assertTrue(legit["ok"])


class DoctorTest(GatewayTestCase):
    def test_doctor_checks_pass(self):
        cfg = {**self.client_cfg(), "bot_username": "bot_one",
               "owner_ids": [OWNER]}
        self.gw.poll_once(self.bot1)  # fresh last_poll_at for doctor
        checks = doctor.run_checks(
            cfg, tg_call=lambda method: {"ok": True, "result": {
                "id": BOT1, "username": "bot_one"}},
            now=self.clock[0])
        self.assertTrue(all(ok for _, ok, _ in checks), checks)

    def test_doctor_config_rejects_http_remote(self):
        cfg = {"gateway_base_url": "http://203.0.113.9:8787",
               "client_id": "c", "bot_id": 1, "bot_username": "b",
               "owner_ids": [1]}
        _, ok, detail = doctor.check_config(cfg)
        self.assertFalse(ok)
        self.assertIn("cleartext", detail)


if __name__ == "__main__":
    unittest.main()
