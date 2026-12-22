"""Local tests for the Muse-side helper scripts (no network)."""
import importlib.util
import json
import os
import sqlite3
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tg = load("tg", "tools/tg.py")
bus = load("bus", "tools/bus.py")
queue = load("queue", "tools/queue.py")


class TgTest(unittest.TestCase):
    def test_split_short(self):
        self.assertEqual(tg.split_text("hello"), ["hello"])

    def test_split_respects_limit_and_is_lossless(self):
        text = "段落一。\n" * 800
        chunks = tg.split_text(text)
        self.assertTrue(all(len(c) <= 4096 for c in chunks))
        self.assertEqual(
            "".join(chunks).replace("\n", "").replace(" ", ""),
            text.replace("\n", "").replace(" ", ""),
        )

    def test_split_hard_cut(self):
        self.assertEqual([len(c) for c in tg.split_text("x" * 9000)], [4096, 4096, 808])

    def test_coerce_chat_id(self):
        self.assertEqual(tg.coerce_chat_id("-100123"), -100123)
        self.assertEqual(tg.coerce_chat_id("@channel"), "@channel")

    def test_validate_commands_defaults(self):
        self.assertEqual(
            [c["command"] for c in tg.validate_commands(tg.DEFAULT_COMMANDS)],
            ["start", "help", "status", "whoami", "allow", "deny", "list"],
        )

    def test_validate_commands_normalizes_and_rejects(self):
        self.assertEqual(
            tg.validate_commands([{"command": "/start", "description": " hi "}]),
            [{"command": "start", "description": "hi"}],
        )
        with self.assertRaises(ValueError):
            tg.validate_commands([{"command": "Bad Name", "description": "x"}])
        with self.assertRaises(ValueError):
            tg.validate_commands([
                {"command": "start", "description": "x"},
                {"command": "start", "description": "y"},
            ])
        with self.assertRaises(ValueError):
            tg.validate_commands([])

    def test_build_profile_params_limits(self):
        desc, short = tg.build_profile_params()
        self.assertLessEqual(len(desc["description"]), 512)
        self.assertLessEqual(len(short["short_description"]), 120)
        with self.assertRaises(ValueError):
            tg.build_profile_params(description="x" * 513)
        with self.assertRaises(ValueError):
            tg.build_profile_params(short_description="x" * 121)


class QueueTest(unittest.TestCase):
    """Gateway client config/token handling (tools/gateway_api.py)."""

    def test_load_cfg_requires_gateway_url(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"client_id": "x"}, fh)
            with self.assertRaises(SystemExit):
                queue.load_cfg(path)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"gateway_base_url": "https://bridge.example.com/",
                           "client_id": "c1"}, fh)
            cfg = queue.load_cfg(path)
            self.assertEqual(cfg["gateway_base_url"],
                             "https://bridge.example.com")
            # legacy/unknown keys are rejected, not ignored
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"gateway_base_url": "https://bridge.example.com",
                           "worker_base_url": "https://old.example"}, fh)
            with self.assertRaises(SystemExit):
                queue.load_cfg(path)

    def test_client_token_env_and_file(self):
        import tempfile
        gateway_api = queue.gateway_api
        old = os.environ.pop("TELEGRAM_BRIDGE_CLIENT_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "token")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("file-token\n")
                self.assertEqual(
                    gateway_api.client_token({"client_token_file": path}),
                    "file-token")
                os.environ["TELEGRAM_BRIDGE_CLIENT_TOKEN"] = "env-token"
                self.assertEqual(
                    gateway_api.client_token({"client_token_file": path}),
                    "env-token")
            del os.environ["TELEGRAM_BRIDGE_CLIENT_TOKEN"]
            with self.assertRaises(SystemExit):
                gateway_api.client_token({})
        finally:
            os.environ.pop("TELEGRAM_BRIDGE_CLIENT_TOKEN", None)
            if old is not None:
                os.environ["TELEGRAM_BRIDGE_CLIENT_TOKEN"] = old

    def test_peek_path_carries_client_id(self):
        gateway_api = queue.gateway_api
        self.assertEqual(gateway_api.peek_path({"client_id": "a b"}),
                         "/peek?client_id=a+b")
        self.assertEqual(
            gateway_api.peek_path({"client_id": "c1", "bot_id": 1001}),
            "/peek?client_id=c1&bot_id=1001")
        self.assertEqual(gateway_api.peek_path({}), "/peek")


class ClaimSqlTest(unittest.TestCase):
    """Claim SQL semantics against the gateway SQLite schema."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        from muse_telegram_gateway.store import SCHEMA
        self.db.executescript(SCHEMA)
        now = int(time.time())
        for i in range(1, 6):
            self.db.execute(
                "INSERT INTO updates (client_id, bot_id, update_id, chat_id, payload, received_at)"
                " VALUES ('c1', 1001, ?, 100, '{}', ?)", (i, now))
        self.db.execute(
            "INSERT INTO updates (client_id, bot_id, update_id, chat_id, payload, status,"
            " received_at, claimed_at, claim_token, attempts)"
            " VALUES ('c1',1001,6,100,'{}','processing',?,?,'old',1)", (now, now - 1000))
        self.db.execute(
            "INSERT INTO updates (client_id, bot_id, update_id, chat_id, payload, status,"
            " received_at, claimed_at, claim_token, attempts)"
            " VALUES ('c1',1001,7,100,'{}','processing',?,?,'fresh',1)", (now, now))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def claim(self, token, limit):
        self.db.execute(
            "UPDATE updates SET status='processing', claimed_at=CAST(strftime('%s','now') AS INTEGER), claim_token=?, attempts=attempts+1"
            " WHERE seq IN (SELECT seq FROM updates"
            "  WHERE status='pending' OR (status='processing' AND claimed_at < CAST(strftime('%s','now') AS INTEGER) - 600)"
            "  ORDER BY seq LIMIT ?)", (token, limit))
        self.db.commit()
        return [r[0] for r in self.db.execute(
            "SELECT update_id FROM updates WHERE claim_token=? ORDER BY update_id", (token,))]

    def test_batches_disjoint_and_stale_reclaimed(self):
        self.assertEqual(self.claim("tokA", 3), [1, 2, 3])
        self.assertEqual(self.claim("tokB", 10), [4, 5, 6])  # stale 6 reclaimed, fresh 7 untouched

    def test_done_requires_token(self):
        self.claim("tokA", 3)
        cur = self.db.execute(
            "UPDATE updates SET status='done', done_at=CAST(strftime('%s','now') AS INTEGER)"
            " WHERE update_id=? AND claim_token=? AND status='processing'", (1, "wrong"))
        self.assertEqual(cur.rowcount, 0)
        cur = self.db.execute(
            "UPDATE updates SET status='done', done_at=CAST(strftime('%s','now') AS INTEGER)"
            " WHERE update_id=? AND claim_token=? AND status='processing'", (1, "tokA"))
        self.assertEqual(cur.rowcount, 1)

    def test_fail_to_failed_after_max_attempts(self):
        self.claim("tokA", 3)
        self.db.execute("UPDATE updates SET attempts=3 WHERE update_id=2")
        self.db.execute(
            "UPDATE updates SET status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'pending' END,"
            " claim_token=NULL WHERE update_id=? AND claim_token=? AND status='processing'", (2, "tokA"))
        self.assertEqual(
            self.db.execute("SELECT status FROM updates WHERE update_id=2").fetchone()[0], "failed")


doctor = load("doctor", "tools/doctor.py")


class DoctorTest(unittest.TestCase):
    def test_doctor_config_check(self):
        name, ok, _ = doctor.check_config({})
        self.assertFalse(ok)
        name, ok, _ = doctor.check_config({
            "gateway_base_url": "https://bridge.example.com",
            "client_id": "c1", "bot_id": 1,
            "bot_username": "b", "owner_ids": [1]})
        self.assertTrue(ok)

    def test_doctor_config_rejects_placeholder_owners(self):
        base = {"gateway_base_url": "https://bridge.example.com",
                "client_id": "c1", "bot_id": 1, "bot_username": "b"}
        for owners in ([0], [], ["111"], [True]):
            name, ok, _ = doctor.check_config({**base, "owner_ids": owners})
            self.assertFalse(ok, owners)
        name, ok, _ = doctor.check_config({**base, "bot_id": 0, "owner_ids": [1]})
        self.assertFalse(ok)

    def test_summarize_updates(self):
        rows = tg.summarize_updates([
            {"update_id": 7, "message": {"message_id": 1,
             "chat": {"id": 111, "type": "private"},
             "from": {"id": 111, "is_bot": False, "username": "walker"},
             "text": "/start"}},
            {"update_id": 8, "callback_query": {"id": "c",
             "from": {"id": 222, "is_bot": False},
             "message": {"message_id": 2, "chat": {"id": -9, "type": "supergroup"},
                         "from": {"id": 999, "is_bot": True}}}},
            "junk",
        ])
        self.assertEqual(rows[0]["user_id"], 111)
        self.assertEqual(rows[0]["chat_type"], "private")
        self.assertEqual(rows[0]["text_preview"], "/start")
        # callback sender is the clicker, not the bot that sent the message
        self.assertEqual(rows[1]["user_id"], 222)
        self.assertEqual(len(rows), 2)


class MultiBridgeTest(unittest.TestCase):
    def test_queue_config_override(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config-2.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"gateway_base_url": "https://bridge.example.com",
                           "client_id": "second"}, fh)
            cfg = queue.load_cfg(path)
            self.assertEqual(cfg["client_id"], "second")

    def test_tg_credential_env_override(self):
        old = os.environ.get("TELEGRAM_BOT_CREDENTIAL")
        os.environ["TELEGRAM_BOT_CREDENTIAL"] = "custom.telegram-bot-2"
        try:
            tg2 = load("tg2", "tools/tg.py")
            self.assertEqual(tg2.CREDENTIAL, "custom.telegram-bot-2")
        finally:
            if old is None:
                del os.environ["TELEGRAM_BOT_CREDENTIAL"]
            else:
                os.environ["TELEGRAM_BOT_CREDENTIAL"] = old


class BusTest(unittest.TestCase):
    """bus.py maps commands onto gateway API calls (fake transport;
    the real gateway flow is covered in tests/test_gateway.py and
    tests/test_bus_sqlite.py)."""

    def setUp(self):
        self.calls = []
        self._orig = bus.gateway_api.request
        def fake(cfg, method, path, body=None, **kw):
            self.calls.append((method, path, body))
            return {"ok": True, "claim_token": "tok", "tasks": [],
                    "primary": True, "shared": True, "holder_bot_id": 111}
        bus.gateway_api.request = fake
        self.cfg = {"gateway_base_url": "https://bridge.example.com"}

    def tearDown(self):
        bus.gateway_api.request = self._orig

    def test_claim_and_orchestration_mapping(self):
        got = bus.claim(self.cfg, 222, 5)
        self.assertEqual(got["claim_token"], "tok")
        self.assertEqual(self.calls[-1],
                         ("POST", "/api/bus/claim", {"bot_id": 222, "limit": 5}))
        won = bus.claim_orchestration(self.cfg, -1001, 41, 111)
        self.assertTrue(won["primary"] and won["shared"])
        self.assertEqual(self.calls[-1][1], "/api/bus/claim-orchestration")

