"""Local tests for the Muse-side helper scripts (no network)."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tg = load("tg", "tools/tg.py")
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

    def test_dispatch_sends_one_complete_task_in_topic(self):
        with mock.patch.object(tg, "call", return_value={"ok": True, "result": {"message_id": 7}}) as call:
            self.assertEqual(tg.dispatch("-10010", "@TargetBot", "文档\n输出两点", thread_id=4),
                             {"ok": True, "message_id": 7, "target": "TargetBot"})
            call.assert_called_once_with("sendMessage", {"chat_id": -10010, "message_thread_id": 4,
                "text": "/task@TargetBot 文档\n输出两点"})
        with mock.patch.object(tg, "call") as call:
            self.assertFalse(tg.dispatch(-10010, "TargetBot", "🧪" * 4096)["ok"])
            self.assertFalse(tg.dispatch(10010, "TargetBot", "hello")["ok"])
            self.assertFalse(tg.dispatch(-10010, "Wrong Target", "hello")["ok"])
            call.assert_not_called()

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


class LocalQueueTest(unittest.TestCase):
    """Use the actual schema and tool SQL against SQLite, not copied queries."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.schema = Path(ROOT, "worker", "schema.sql").read_text(encoding="utf-8")
        self.db.executescript(self.schema)
        self.cfg = {"d1_id": "local-d1", "bot_username": "TargetBot"}
        self.db.executemany("INSERT INTO allowlist (user_id,role,added_at) VALUES (?,?,0)",
                            [(11, "owner"), (22, "member"), (33, "bot")])
        patch = mock.patch.object(queue, "d1_query", side_effect=self.query)
        patch.start()
        self.addCleanup(patch.stop)

    def query(self, cfg, sql, params=None):
        cur = self.db.execute(sql, params or [])
        return {"results": [dict(row) for row in cur.fetchall()],
                "meta": {"changes": cur.rowcount}}

    def add(self, number, chat=-10, user=22, *, partner=False):
        kind = "partner_task" if partner else "human"
        role = "bot" if partner else "member"
        text = "/task@TargetBot Read these public notes.\nReturn two bullets." if partner else "Hello"
        payload = {"update_id": number, "message": {"message_id": 100 + number, "text": text,
            "chat": {"id": chat, "type": "supergroup"}, "from": {"id": user, "is_bot": partner}}}
        self.db.execute("INSERT INTO updates (update_id,chat_id,user_id,kind,sender_role,payload,received_at)"
                        "VALUES (?,?,?,?,?,?,unixepoch())", (number, chat, user, kind, role, json.dumps(payload)))

    def command(self, *args):
        buf = io.StringIO()
        with mock.patch.object(queue, "load_cfg", return_value=self.cfg), \
             mock.patch.object(sys, "argv", ["queue.py", *args]), \
             contextlib.redirect_stdout(buf):
            code = queue.main()
        return code, json.loads(buf.getvalue())

    def test_distinct_chats_claim_in_parallel_and_each_chat_is_serial(self):
        for number, chat in ((1, -10), (2, -10), (3, -11), (4, -12)):
            self.add(number, chat=chat)
        a = queue.claim(self.cfg, 2)
        self.assertEqual([r["update_id"] for r in a["rows"]], [1, 3])
        b = queue.claim(self.cfg, 5)
        self.assertEqual([r["update_id"] for r in b["rows"]], [4])
        self.assertEqual(queue.claim(self.cfg, 5)["rows"], [])
        self.assertEqual(self.command("done", "--update-id", "1", "--claim-token", "wrong")[0], 1)
        self.assertEqual(self.command("done", "--update-id", "1", "--claim-token", a["claim_token"])[0], 0)
        self.assertEqual([r["update_id"] for r in queue.claim(self.cfg, 5)["rows"]], [2])

    def test_stale_lease_recovers_oldest_and_fences_previous_token(self):
        self.add(1)
        self.add(2)
        old = queue.claim(self.cfg, 5)
        self.db.execute("UPDATE updates SET claimed_at=unixepoch()-601 WHERE update_id=1")
        recovered = queue.claim(self.cfg, 5)
        self.assertEqual([r["update_id"] for r in recovered["rows"]], [1])
        self.assertEqual(recovered["rows"][0]["attempts"], 2)
        self.assertNotEqual(old["claim_token"], recovered["claim_token"])
        self.assertEqual(self.command("done", "--update-id", "1",
                                      "--claim-token", old["claim_token"])[0], 1)

    def test_lease_exhaustion_does_not_block_next_message(self):
        self.add(1)
        self.add(2)
        for attempt in range(1, queue.MAX_ATTEMPTS + 1):
            rows = queue.claim(self.cfg, 1)["rows"]
            self.assertEqual((rows[0]["update_id"], rows[0]["attempts"]), (1, attempt))
            self.db.execute("UPDATE updates SET claimed_at=unixepoch()-601 WHERE update_id=1")
        self.assertEqual([r["update_id"] for r in queue.claim(self.cfg, 1)["rows"]], [2])
        self.assertEqual(self.db.execute("SELECT status FROM updates WHERE update_id=1").fetchone()[0],
                         "failed")

    def test_revoked_and_promoted_roles_are_rechecked(self):
        self.add(1)
        self.add(2, chat=-11, user=33, partner=True)
        self.db.execute("UPDATE allowlist SET role='owner' WHERE user_id=22")
        self.db.execute("DELETE FROM allowlist WHERE user_id=33")
        got = queue.claim(self.cfg, 5)["rows"]
        self.assertEqual(got[0]["input"]["role"], "member", "cannot promote an earlier request")
        self.assertEqual(got[1]["input"]["kind"], "ignored")
        self.assertNotIn("payload", got[1])

    def test_new_partner_task_enters_session_without_bus_id(self):
        self.add(1, user=33, partner=True)
        a, = queue.claim(self.cfg, 5)["rows"]
        self.assertEqual(a["input"]["kind"], "partner_task")
        self.assertEqual(a["input"]["role"], "bot")
        self.assertEqual(a["input"]["message_id"], 101)
        self.assertEqual(a["input"]["text"], "Read these public notes.\nReturn two bullets.")
        self.assertNotIn("payload", a["input"])

    def test_last_owner_cannot_be_removed_or_demoted(self):
        self.assertEqual(self.command("allowlist", "remove", "--user-id", "11")[0], 1)
        self.assertEqual(self.command("allowlist", "add", "--user-id", "11", "--role", "member")[0], 1)
        self.assertEqual(self.command("allowlist", "add", "--user-id", "44", "--role", "owner")[0], 0)
        self.assertEqual(self.command("allowlist", "remove", "--user-id", "11")[0], 0)

    def test_redeploy_keeps_mutable_roles_and_does_not_restore_removed_seed(self):
        self.db.execute("DELETE FROM allowlist")
        with mock.patch.object(deploy.cf_api, "d1_query",
                               side_effect=lambda acc, d1, sql, params=None: self.query({}, sql, params)):
            deploy.seed_allowlist("local", "local-d1", [11], [22], [33])
            self.assertEqual([r[0] for r in self.db.execute("SELECT user_id FROM allowlist ORDER BY user_id")],
                             [11, 22, 33])
            self.db.execute("DELETE FROM allowlist WHERE user_id=33")
            deploy.seed_allowlist("local", "local-d1", [11], [22], [33])
            self.assertIsNone(self.db.execute("SELECT * FROM allowlist WHERE user_id=33").fetchone())
            with self.assertRaises(SystemExit):
                deploy.seed_allowlist("local", "local-d1", [11], [11], [])

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline cross-layer check")
    def test_dispatch_round_trip_into_own_sqlite_queue(self):
        # A's actual helper builds the sendMessage payload. B's actual
        # Worker admits it, and the resulting SQL/binds are then run by
        # B's actual SQLite schema and claimed with the Python tool.
        with mock.patch.object(tg, "call", return_value={"ok": True, "result": {"message_id": 50}}) as call:
            self.assertTrue(tg.dispatch(-10, "TargetBot", "Summarize the public notes.")["ok"])
            wire = call.call_args.args[1]
        source = """
import {readFileSync} from 'node:fs';
const api = JSON.parse(process.argv[1]);
const src = readFileSync('worker/worker.js');
const {default: worker} = await import('data:text/javascript;base64,'+src.toString('base64'));
const update = {update_id: 80, message: {message_id: 50, text: api.text,
  from: {id: 33, is_bot: true}, chat: {id: api.chat_id, type: 'supergroup'}}};
const request = new Request('https://offline.invalid/tg-webhook', {method: 'POST',
  headers: {'x-telegram-bot-api-secret-token': 'offline-fixture'}, body: JSON.stringify(update)});
let insert;
const response = await worker.fetch(request, {
  WEBHOOK_SECRET: 'offline-fixture', BOT_USERNAME: 'TargetBot', BOT_ID: '7', PARTNER_CHAT_IDS: '-10',
  DB: {prepare(sql) { return {bind(...params) { return {
    first: async () => ({role: 'bot'}),
    run: async () => { insert = {sql, params}; return {meta: {changes: 1}}; },
  }; }}; }},
});
console.log(JSON.stringify({result: await response.json(), insert}));
"""
        output = subprocess.run(["node", "--input-type=module", "-e", source, json.dumps(wire)],
                                cwd=ROOT, capture_output=True, check=True, text=True).stdout
        delivered = json.loads(output)
        self.assertEqual(delivered["result"], {"ok": True, "inserted": 1})
        self.db.execute(delivered["insert"]["sql"], delivered["insert"]["params"])
        a = sqlite3.connect(":memory:")
        self.addCleanup(a.close)
        a.executescript(self.schema)
        self.assertEqual(a.execute("SELECT COUNT(*) FROM updates").fetchone()[0], 0)
        claimed, = queue.claim(self.cfg, 5)["rows"]
        self.assertEqual(claimed["input"], {"kind": "partner_task", "role": "bot",
                         "text": "Summarize the public notes.", "message_id": 50,
                         "message_thread_id": None})

    def test_fresh_schema_accepts_only_valid_kind_and_role_combinations(self):
        fresh = sqlite3.connect(":memory:")
        self.addCleanup(fresh.close)
        fresh.executescript(self.schema)
        fresh.executescript(self.schema)
        statement = ("INSERT INTO updates (update_id,user_id,kind,sender_role,payload,received_at)"
                     " VALUES (?,?,?,?,?,unixepoch())")
        with self.assertRaises(sqlite3.IntegrityError):
            fresh.execute(statement, (1, 33, "partner_task", "owner", "{}"))
        fresh.execute(statement, (1, 33, "partner_task", "bot", "{}"))
        self.assertEqual(fresh.execute("SELECT status FROM updates").fetchone()[0], "pending")

    def test_peek_sql_skips_busy_chat_and_counts_backlog_when_lease_is_released(self):
        self.add(1)
        self.add(2)
        self.add(3, chat=-11)
        worker_code = Path(ROOT, "worker", "worker.js").read_text(encoding="utf-8")
        sql = worker_code.split("const PEEK_SQL = \x60")[1].split("\x60", 1)[0]
        a = queue.claim(self.cfg, 1)
        got = dict(self.db.execute(sql, [int(time.time()) - 600]).fetchone())
        self.assertEqual((got["pending"], got["ready"], got["stale_processing"]), (2, 1, 0))
        self.command("done", "--update-id", "1", "--claim-token", a["claim_token"])
        got = dict(self.db.execute(sql, [int(time.time()) - 600]).fetchone())
        self.assertEqual((got["pending"], got["ready"]), (2, 2))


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
        meta = deploy.build_metadata("d1-uuid", "s3cret", "walker_bot", 999, partner_chat_ids=[-1001, -1002])
        names = {b["name"]: b for b in meta["bindings"]}
        self.assertEqual(names["DB"]["type"], "d1")
        self.assertEqual(names["DB"]["id"], "d1-uuid")
        self.assertEqual(names["WEBHOOK_SECRET"]["type"], "secret_text")
        self.assertNotIn("OWNER_IDS", names)
        self.assertEqual(names["PARTNER_CHAT_IDS"]["text"], "-1001,-1002")
        self.assertEqual(names["STRICT_COMMANDS"]["text"], "1")
        self.assertEqual(names["BOT_USERNAME"]["text"], "walker_bot")
        self.assertEqual(meta["keep_bindings"], ["secret_text", "secret_key"])
        self.assertTrue(meta["compatibility_date"])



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
        self.assertEqual(payload["allowed_updates"], ["message", "edited_message", "callback_query"])
        self.assertEqual(payload["allowed_updates"], list(tg.WEBHOOK_UPDATES))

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

    def test_doctor_checks_d1_for_effective_owner(self):
        for rows, expected in (([{"role": "member", "n": 1}], False),
                               ([{"role": "owner", "n": 1}], True)):
            with mock.patch.object(doctor.cf_api, "d1_query", return_value={"results": rows}):
                result = doctor.check_allowlist({"d1_id": "test", "account_id": "x"})
                self.assertEqual(result[1], expected)
        _, ok, _ = doctor.check_config({
            "d1_id": "x", "worker_base_url": "https://w", "bot_id": 0, "bot_username": "b"})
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


if __name__ == "__main__":
    unittest.main()
