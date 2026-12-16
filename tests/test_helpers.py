"""Local tests for the Muse-side helper scripts (no network)."""
import importlib.util
import json
import os
import sqlite3
import sys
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
deploy = load("deploy", "tools/deploy.py")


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
    def test_unwrap_direct(self):
        direct = {"success": True, "results": [{"n": 1}], "meta": {"changes": 1}}
        self.assertIs(queue.find_query_result(direct), direct)

    def test_unwrap_envelope(self):
        envelope = {"success": True, "errors": [],
                    "result": [{"success": True, "results": [], "meta": {"changes": 2}}]}
        self.assertEqual(queue.find_query_result(envelope)["meta"]["changes"], 2)

    def test_unwrap_connector_wrap(self):
        wrapped = {"ok": True, "result": {"success": True, "results": [{"a": 1}], "meta": {}}}
        self.assertEqual(queue.find_query_result(wrapped)["results"], [{"a": 1}])

    def test_unwrap_none_and_changes(self):
        self.assertIsNone(queue.find_query_result({"ok": True}))
        self.assertEqual(queue.changes_of({"meta": {"changes": 0}}), 0)
        self.assertIsNone(queue.changes_of({}))


class ClaimSqlTest(unittest.TestCase):
    """The claim SQL from tools/queue.py, exercised against SQLite (D1 is SQLite)."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        with open(os.path.join(ROOT, "worker", "schema.sql"), encoding="utf-8") as fh:
            self.db.executescript(fh.read())
        now = int(time.time())
        for i in range(1, 6):
            self.db.execute(
                "INSERT INTO updates (update_id, chat_id, payload, received_at) VALUES (?,?,?,?)",
                (i, 100, "{}", now))
        self.db.execute(
            "INSERT INTO updates (update_id, chat_id, payload, status, received_at, claimed_at, claim_token, attempts)"
            " VALUES (6,100,'{}','processing',?,?,'old',1)", (now, now - 1000))
        self.db.execute(
            "INSERT INTO updates (update_id, chat_id, payload, status, received_at, claimed_at, claim_token, attempts)"
            " VALUES (7,100,'{}','processing',?,?,'fresh',1)", (now, now))
        self.db.commit()

    def claim(self, token, limit):
        self.db.execute(
            "UPDATE updates SET status='processing', claimed_at=unixepoch(), claim_token=?, attempts=attempts+1"
            " WHERE update_id IN (SELECT update_id FROM updates"
            "  WHERE status='pending' OR (status='processing' AND claimed_at < unixepoch() - 600)"
            "  ORDER BY update_id LIMIT ?)", (token, limit))
        self.db.commit()
        return [r[0] for r in self.db.execute(
            "SELECT update_id FROM updates WHERE claim_token=? ORDER BY update_id", (token,))]

    def test_batches_disjoint_and_stale_reclaimed(self):
        self.assertEqual(self.claim("tokA", 3), [1, 2, 3])
        self.assertEqual(self.claim("tokB", 10), [4, 5, 6])  # stale 6 reclaimed, fresh 7 untouched

    def test_done_requires_token(self):
        self.claim("tokA", 3)
        cur = self.db.execute(
            "UPDATE updates SET status='done', done_at=unixepoch()"
            " WHERE update_id=? AND claim_token=? AND status='processing'", (1, "wrong"))
        self.assertEqual(cur.rowcount, 0)
        cur = self.db.execute(
            "UPDATE updates SET status='done', done_at=unixepoch()"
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


class DeployTest(unittest.TestCase):
    def test_choose_account_single(self):
        self.assertEqual(deploy.choose_account([{"id": "a1", "name": "Mine"}]), "a1")

    def test_choose_account_none_visible(self):
        with self.assertRaises(SystemExit) as ctx:
            deploy.choose_account([])
        self.assertIn("no Cloudflare account is visible", str(ctx.exception))
        self.assertIn("--account-id", str(ctx.exception))

    def test_choose_account_multiple(self):
        with self.assertRaises(SystemExit) as ctx:
            deploy.choose_account([{"id": "a1", "name": "One"}, {"id": "a2", "name": "Two"}])
        self.assertIn("multiple Cloudflare accounts", str(ctx.exception))
        self.assertIn("a2", str(ctx.exception))

    def test_parse_owner_ids_valid(self):
        self.assertEqual(deploy.parse_owner_ids("111, 222"), [111, 222])
        self.assertEqual(deploy.parse_owner_ids("111,111"), [111])

    def test_parse_owner_ids_fail_closed(self):
        for raw in ("", "  ", "0", "-5", "abc", "111,xyz"):
            with self.assertRaises(SystemExit, msg=raw):
                deploy.parse_owner_ids(raw)

    def test_metadata_bindings(self):
        meta = deploy.build_metadata("d1-uuid", "s3cret", [111, 222], "walker_bot", 999)
        names = {b["name"]: b for b in meta["bindings"]}
        self.assertEqual(names["DB"]["type"], "d1")
        self.assertEqual(names["DB"]["id"], "d1-uuid")
        self.assertEqual(names["WEBHOOK_SECRET"]["type"], "secret_text")
        self.assertEqual(names["OWNER_IDS"]["text"], "111,222")
        self.assertEqual(names["BOT_USERNAME"]["text"], "walker_bot")
        self.assertEqual(meta["keep_bindings"], ["secret_text", "secret_key"])
        self.assertTrue(meta["compatibility_date"])


if __name__ == "__main__":
    unittest.main()


cf_api = load("cf_api", "tools/cf_api.py")


class CfApiTest(unittest.TestCase):
    def test_multipart_contains_both_parts(self):
        body, content_type = cf_api.build_multipart({"main_module": "worker.js"}, "export default {}")
        text = body.decode("utf-8")
        self.assertIn('name="metadata"', text)
        self.assertIn('name="worker.js"; filename="worker.js"', text)
        self.assertIn("application/javascript+module", text)
        self.assertIn("multipart/form-data; boundary=", content_type)
        boundary = content_type.split("boundary=")[1]
        self.assertTrue(text.endswith(f"--{boundary}--\r\n"))

    def test_normalize_d1_envelope(self):
        envelope = {"success": True, "result": [
            {"success": True, "results": [{"n": 1}], "meta": {"changes": 1}}]}
        got = cf_api.normalize_d1(envelope)
        self.assertEqual(got["results"], [{"n": 1}])
        self.assertEqual(got["meta"]["changes"], 1)

    def test_normalize_d1_error_raises(self):
        with self.assertRaises(SystemExit):
            cf_api.normalize_d1({"__cf_error": "HTTP 403: nope"})
        with self.assertRaises(SystemExit):
            cf_api.normalize_d1({"success": False, "errors": [{"message": "bad"}]})

    def test_direct_request_sends_bearer_and_json(self):
        captured = {}

        class FakeResp:
            def read(self):
                return b'{"success": true, "result": []}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["auth"] = req.headers.get("Authorization")
            captured["body"] = req.data
            return FakeResp()

        old = os.environ.get("CF_API_TOKEN")
        os.environ["CF_API_TOKEN"] = "test-token"
        try:
            self.assertEqual(cf_api.mode(), "direct")
            got = cf_api._direct_http("POST", "/accounts/a/d1/database/d/query",
                                      {"sql": "SELECT 1"}, opener=fake_opener)
        finally:
            if old is None:
                del os.environ["CF_API_TOKEN"]
            else:
                os.environ["CF_API_TOKEN"] = old
        self.assertTrue(got["success"])
        self.assertEqual(captured["url"],
                         "https://api.cloudflare.com/client/v4/accounts/a/d1/database/d/query")
        self.assertEqual(captured["auth"], "Bearer test-token")
        self.assertEqual(json.loads(captured["body"]), {"sql": "SELECT 1"})

    def test_connector_mode_without_token(self):
        old = os.environ.pop("CF_API_TOKEN", None)
        old_vault = os.environ.pop("CF_VIA_VAULT", None)
        try:
            self.assertEqual(cf_api.mode(), "connector")
            os.environ["CF_VIA_VAULT"] = "1"
            self.assertEqual(cf_api.mode(), "direct")
            self.assertTrue(cf_api._vault_mode())
            self.assertIsNone(cf_api._token())
        finally:
            os.environ.pop("CF_VIA_VAULT", None)
            if old is not None:
                os.environ["CF_API_TOKEN"] = old
            if old_vault is not None:
                os.environ["CF_VIA_VAULT"] = old_vault


doctor = load("doctor", "tools/doctor.py")


class SelfManagedTest(unittest.TestCase):
    def test_parse_env_text(self):
        values = cf_api.parse_env_text(
            "# comment\nCF_API_TOKEN=abc123\nCF_ACCOUNT_ID = \"acc-1\"\n\nBADLINE\nBOT_TOKEN='tok'\n")
        self.assertEqual(values, {"CF_API_TOKEN": "abc123", "CF_ACCOUNT_ID": "acc-1",
                                  "BOT_TOKEN": "tok"})

    def test_explain_error_token_rejected(self):
        hint = cf_api.explain_error({"__cf_error": "HTTP 401: Invalid API Token"})
        self.assertIn("rejected", hint)

    def test_explain_error_permission(self):
        hint = cf_api.explain_error({"success": False, "errors": [{"code": 10002, "message": "permission"}]})
        self.assertIn("D1: Edit", hint)

    def test_set_webhook_payload(self):
        payload = deploy.build_set_webhook_payload("https://w.example/tg-webhook", "s3cret")
        self.assertEqual(payload["secret_token"], "s3cret")
        self.assertEqual(payload["allowed_updates"], ["message", "edited_message"])

    def test_telegram_set_webhook_request(self):
        captured = {}

        class FakeResp:
            def read(self):
                return b'{"ok": true, "result": true}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            return FakeResp()

        got = deploy.telegram_set_webhook("123:abc", "https://w.example/tg-webhook", "s3cret",
                                          opener=fake_opener)
        self.assertTrue(got["ok"])
        self.assertEqual(captured["url"], "https://api.telegram.org/bot123:abc/setWebhook")
        self.assertEqual(captured["body"]["url"], "https://w.example/tg-webhook")

    def test_doctor_config_check(self):
        name, ok, _ = doctor.check_config({"d1_id": "x"})
        self.assertFalse(ok)
        name, ok, _ = doctor.check_config({
            "d1_id": "x", "worker_base_url": "https://w", "bot_id": 1,
            "bot_username": "b", "owner_ids": [1]})
        self.assertTrue(ok)

    def test_doctor_config_rejects_placeholder_owners(self):
        base = {"d1_id": "x", "worker_base_url": "https://w", "bot_id": 1,
                "bot_username": "b"}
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
                json.dump({"d1_id": "abcd1234-ef56-7890-abcd-ef1234567890"}, fh)
            cfg = queue.load_cfg(path)
            self.assertEqual(cfg["d1_id"], "abcd1234-ef56-7890-abcd-ef1234567890")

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
    """bus.py claim/complete flow against SQLite via a d1_query shim."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            "CREATE TABLE bot_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " from_bot INTEGER, to_bot INTEGER, chat_id INTEGER, reply_to INTEGER,"
            " task TEXT, status TEXT DEFAULT 'pending', result TEXT,"
            " created_at INTEGER, claimed_at INTEGER, claim_token TEXT,"
            " attempts INTEGER DEFAULT 0, done_at INTEGER, reported_at INTEGER);"
            "CREATE TABLE bot_claims (chat_id INTEGER, message_id INTEGER,"
            " bot_id INTEGER, claimed_at INTEGER, PRIMARY KEY (chat_id, message_id));"
        )
        def shim(cfg, sql, params=None):
            cur = self.db.execute(sql, params or [])
            self.db.commit()
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            return {"success": True, "results": rows,
                    "meta": {"changes": cur.rowcount, "last_row_id": cur.lastrowid}}
        self._orig = bus.d1_query
        bus.d1_query = shim
        self.cfg = {"bus_d1_id": "testdb-1234"}

    def tearDown(self):
        bus.d1_query = self._orig

    def test_dispatch_claim_complete_report(self):
        bus.d1_query(self.cfg,
                     "INSERT INTO bot_tasks (from_bot, to_bot, chat_id, reply_to, task, status, created_at)"
                     " VALUES (?, ?, ?, ?, ?, 'pending', unixepoch())",
                     [111, 222, -1001, 7, "做报表"])
        got = bus.claim(self.cfg, 222, 5)
        self.assertEqual(len(got["tasks"]), 1)
        task = got["tasks"][0]
        self.assertEqual(task["from_bot"], 111)
        # another claim by a different bot gets nothing
        self.assertEqual(bus.claim(self.cfg, 333, 5)["tasks"], [])
        # complete with wrong token fails, right token succeeds
        bad = bus.d1_query(self.cfg,
                           "UPDATE bot_tasks SET status='done', result=?, done_at=unixepoch()"
                           " WHERE id=? AND claim_token=? AND status='processing'",
                           ["x", task["id"], "wrong"])
        self.assertEqual(bus.changes_of(bad), 0)
        ok = bus.d1_query(self.cfg,
                          "UPDATE bot_tasks SET status='done', result=?, done_at=unixepoch()"
                          " WHERE id=? AND claim_token=? AND status='processing'",
                          ["报表已生成", task["id"], got["claim_token"]])
        self.assertEqual(bus.changes_of(ok), 1)
        stats = bus.d1_query(self.cfg,
                             "SELECT SUM(CASE WHEN from_bot=? AND status='done' AND reported_at IS NULL"
                             " THEN 1 ELSE 0 END) AS n FROM bot_tasks", [111])
        self.assertEqual(stats["results"][0]["n"], 1)

    def test_orchestration_claim_single_winner(self):
        sql = ("INSERT OR IGNORE INTO bot_claims (chat_id, message_id, bot_id, claimed_at)"
               " VALUES (?, ?, ?, unixepoch())")
        first = bus.d1_query(self.cfg, sql, [-1001, 40, 111])
        second = bus.d1_query(self.cfg, sql, [-1001, 40, 222])
        self.assertEqual(bus.changes_of(first), 1)
        self.assertEqual(bus.changes_of(second), 0)
        holder = bus.d1_query(self.cfg,
                              "SELECT bot_id FROM bot_claims WHERE chat_id=? AND message_id=?",
                              [-1001, 40])
        self.assertEqual(holder["results"][0]["bot_id"], 111)

    def test_shared_bus_detection_and_claim(self):
        self.assertTrue(bus.is_shared_bus({"bus_d1_id": "busdb-1234", "d1_id": "queuedb-99"}))
        self.assertFalse(bus.is_shared_bus({"d1_id": "queuedb-99"}))
        self.assertFalse(bus.is_shared_bus({"bus_d1_id": "queuedb-99", "d1_id": "queuedb-99"}))
        shared_cfg = dict(self.cfg, _bus_shared=True)
        won = bus.claim_orchestration(shared_cfg, -1001, 41, 111)
        self.assertTrue(won["primary"] and won["shared"])
        lost = bus.claim_orchestration(shared_cfg, -1001, 41, 222)
        self.assertFalse(lost["primary"])
        self.assertEqual(lost["holder_bot_id"], 111)
        local = bus.claim_orchestration({"bus_d1_id": "testdb-1234"}, -1001, 42, 111)
        self.assertTrue(local["primary"])
        self.assertFalse(local["shared"])
        self.assertIn("bus_not_shared", local["note"])
