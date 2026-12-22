"""End-to-end tests for bus.py / queue.py against a real gateway.

The helper tests in test_helpers.py fake the transport, so the actual
claim/complete/fail flow never runs there. These tests spin up the
real VPS gateway (src/muse_telegram_gateway) on an ephemeral localhost port with
a temp SQLite DB and drive the repo's real CLI code paths over HTTP:
orchestration arbitration, dispatch, stale reclaim, the retry cap,
and the queue's double-claim guard. Telegram is never contacted
(updates are ingested directly). No external network.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import muse_telegram_gateway as gateway
bus = load("bus_sqlite", "tools/bus.py")
queue = load("queue_sqlite", "tools/queue.py")

BOT1, BOT2, BOT3 = 1001, 1002, 1003
OWNER = 111
CHAT, MSG = -100555, 42
TOKEN = "sqlite-test-token"


class GatewayBackedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.tmp.name, "gw.db")
        bots = [{"bot_id": b, "username": f"bot_{b}",
                 "bot_token": f"{b}:fake", "owner_ids": [OWNER],
                 "partner_bot_ids": [x for x in (BOT1, BOT2, BOT3) if x != b]}
                for b in (BOT1, BOT2, BOT3)]
        cfg = gateway.parse_config({
            "listen": {"host": "127.0.0.1", "port": 0},
            "db_path": db_path,
            "clients": [{"client_id": "test-client",
                         "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
                         "bots": bots}],
        })
        self.gw = gateway.Gateway(cfg, transport=lambda *a: {"ok": True, "result": []})
        self.httpd = gateway.make_server(self.gw)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.05),
            daemon=True)
        self.thread.start()
        base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        token_path = os.path.join(self.tmp.name, "token")
        with open(token_path, "w", encoding="utf-8") as fh:
            fh.write(TOKEN)
        self.cfg = {"gateway_base_url": base, "client_id": "test-client",
                    "bot_id": BOT1, "client_token_file": token_path}
        self.cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as fh:
            json.dump(self.cfg, fh)

    def tearDown(self):
        self.gw.close()
        self.tmp.cleanup()

    def q(self, sql, params=()):
        with self.gw.lock:
            cur = self.gw.db.execute(sql, list(params))
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            self.gw.db.commit()
            return rows

    def bus_main(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bus.main(["--config", self.cfg_path] + argv)
        return json.loads(buf.getvalue())

    def create(self, to_bot, task="task"):
        return self.bus_main(["create", "--from-bot", str(BOT1),
                              "--to-bot", str(to_bot), "--task", task])

    def test_orchestration_first_claim_wins(self):
        r1 = bus.claim_orchestration(self.cfg, CHAT, MSG, BOT1)
        r2 = bus.claim_orchestration(self.cfg, CHAT, MSG, BOT2)
        self.assertTrue(r1["primary"])
        self.assertFalse(r2["primary"])
        self.assertEqual(r2["holder_bot_id"], BOT1)
        self.assertTrue(r1["shared"])

    def test_orchestration_concurrent_single_winner(self):
        wins = []

        def race(bot_id):
            if bus.claim_orchestration(self.cfg, CHAT, 999, bot_id)["primary"]:
                wins.append(bot_id)
        # same-holder retries are idempotent primary, so several
        # threads of the winning bot may report primary; exactly one
        # distinct bot may win.

        threads = [threading.Thread(target=race, args=(BOT1 + i % 3,))
                   for i in range(8)]
        # distinct bot ids are not required; arbitration is per message
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(wins)), 1)

    def test_dispatch_claim_complete_and_forged_token(self):
        t = self.create(BOT2, "查港股收盘")
        claimed = bus.claim(self.cfg, BOT2, 5)
        self.assertEqual([x["id"] for x in claimed["tasks"]], [t["task_id"]])
        forged = self.bus_main(["complete", "--task-id", str(t["task_id"]),
                                "--claim-token", "forged", "--result", "x"])
        self.assertFalse(forged["ok"])
        done = self.bus_main(["complete", "--task-id", str(t["task_id"]),
                              "--claim-token", claimed["claim_token"],
                              "--result", "恒指收涨 0.47%"])
        self.assertTrue(done["ok"])

    def test_stale_task_reclaim_and_old_token_invalid(self):
        t = self.create(BOT3)
        first = bus.claim(self.cfg, BOT3, 5)
        self.assertEqual(len(first["tasks"]), 1)
        self.assertEqual(bus.claim(self.cfg, BOT3, 5)["tasks"], [])
        self.q("UPDATE bot_tasks SET claimed_at = ? WHERE id=?",
               [int(time.time()) - 601, t["task_id"]])
        second = bus.claim(self.cfg, BOT3, 5)
        self.assertEqual(len(second["tasks"]), 1)
        self.assertEqual(second["tasks"][0]["attempts"], 2)
        stale_done = self.bus_main(["complete", "--task-id", str(t["task_id"]),
                                    "--claim-token", first["claim_token"],
                                    "--result", "late"])
        self.assertFalse(stale_done["ok"])

    def test_fail_retry_cap(self):
        t = self.create(BOT2)
        statuses = []
        for _ in range(3):
            claimed = bus.claim(self.cfg, BOT2, 5)
            self.bus_main(["fail", "--task-id", str(t["task_id"]),
                           "--claim-token", claimed["claim_token"],
                           "--error", "boom"])
            statuses.append(self.q(
                "SELECT status FROM bot_tasks WHERE id=?", [t["task_id"]])[0]["status"])
        self.assertEqual(statuses, ["pending", "pending", "failed"])

    def test_claim_task_only_target_bot(self):
        t = self.create(BOT3)
        steal = self.bus_main(["claim-task", "--task-id", str(t["task_id"]),
                               "--bot-id", str(BOT2)])
        self.assertFalse(steal["ok"])
        legit = self.bus_main(["claim-task", "--task-id", str(t["task_id"]),
                               "--bot-id", str(BOT3)])
        self.assertTrue(legit["ok"])

    def test_report_aggregation_and_ack(self):
        ids = []
        for bot in (BOT2, BOT3):
            t = self.create(bot)
            claimed = bus.claim(self.cfg, bot, 5)
            self.bus_main(["complete", "--task-id", str(t["task_id"]),
                           "--claim-token", claimed["claim_token"],
                           "--result", f"result-{bot}"])
            ids.append(t["task_id"])
        stats = self.bus_main(["stats", "--bot-id", str(BOT1)])
        self.assertEqual(stats["done_unreported"], 2)
        for tid in ids:
            self.bus_main(["ack-report", "--task-id", str(tid)])
        stats = self.bus_main(["stats", "--bot-id", str(BOT1)])
        self.assertEqual(stats["done_unreported"], 0)

    def test_queue_double_claim_guard_and_stale_takeover(self):
        bot = self.gw.config.bot(BOT1)
        self.gw.ingest_update(bot, {"update_id": 7001, "message": {
            "message_id": 1, "chat": {"id": OWNER, "type": "private"},
            "from": {"id": OWNER, "is_bot": False}, "text": "hi"}})
        self.assertEqual(len(queue.claim(self.cfg, 10, BOT1)["rows"]), 1)
        self.assertEqual(len(queue.claim(self.cfg, 10, BOT1)["rows"]), 0)
        self.q("UPDATE updates SET claimed_at = ? WHERE update_id=7001",
               [int(time.time()) - 601])
        self.assertEqual(len(queue.claim(self.cfg, 10, BOT1)["rows"]), 1)


if __name__ == "__main__":
    unittest.main()
