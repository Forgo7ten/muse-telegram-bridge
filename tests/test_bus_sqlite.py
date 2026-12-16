"""End-to-end SQL tests for bus.py / queue.py against a real SQLite DB.

The helper tests in test_helpers.py mock the D1 layer, so the actual
claim/complete/fail SQL never runs against a database there. D1 is
SQLite-dialect, so these tests back cf_api.d1_query with a local
SQLite file and run the repo's real code paths: orchestration
arbitration, dispatch, stale reclaim, the retry cap, and the queue's
double-claim guard. No network.
"""
import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bus = load("bus_sqlite", "tools/bus.py")
queue = load("queue_sqlite", "tools/queue.py")
cf_api = bus.cf_api

BOT1, BOT2, BOT3 = 1001, 1002, 1003
CHAT, MSG = -100555, 42
CFG = {"account_id": "test-account", "d1_id": "test-queue-db",
       "bus_d1_id": "test-shared-bus", "_bus_shared": True}


class SqliteBackedTest(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._local = threading.local()
        self._real_query = cf_api.d1_query
        self._real_env = cf_api.env_account_id
        cf_api.d1_query = self._fake_d1_query
        cf_api.env_account_id = lambda: "test-account"
        with open(os.path.join(ROOT, "worker/schema.sql"), encoding="utf-8") as fh:
            self._conn().executescript(fh.read())
        fd, self.cfg_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"account_id": "test-account", "d1_id": "test-queue-db",
                       "bus_d1_id": "test-shared-bus"}, fh)

    def tearDown(self):
        cf_api.d1_query = self._real_query
        cf_api.env_account_id = self._real_env
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass
        os.remove(self.cfg_path)

    def _conn(self):
        if not hasattr(self._local, "c"):
            c = sqlite3.connect(self.db_path, timeout=10)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=5000")
            self._local.c = c
        return self._local.c

    def _fake_d1_query(self, account_id, d1_id, sql, params=None):
        c = self._conn()
        cur = c.execute(sql, list(params or []))
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        c.commit()
        return {"success": True, "results": rows,
                "meta": {"changes": cur.rowcount, "last_row_id": cur.lastrowid}}

    def q(self, sql, params=()):
        c = self._conn()
        cur = c.execute(sql, list(params))
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        c.commit()
        return rows

    def bus_main(self, argv):
        old = sys.argv
        sys.argv = ["bus.py", "--config", self.cfg_path] + argv
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                bus.main()
        finally:
            sys.argv = old
        return json.loads(buf.getvalue())

    def create(self, to_bot, task="task"):
        return self.bus_main(["create", "--from-bot", str(BOT1),
                              "--to-bot", str(to_bot), "--task", task])

    def test_orchestration_first_claim_wins(self):
        r1 = bus.claim_orchestration(CFG, CHAT, MSG, BOT1)
        r2 = bus.claim_orchestration(CFG, CHAT, MSG, BOT2)
        self.assertTrue(r1["primary"])
        self.assertFalse(r2["primary"])
        self.assertEqual(r2["holder_bot_id"], BOT1)
        self.assertTrue(r1["shared"])

    def test_orchestration_concurrent_single_winner(self):
        wins = []

        def race(bot_id):
            if bus.claim_orchestration(CFG, CHAT, 999, bot_id)["primary"]:
                wins.append(bot_id)

        threads = [threading.Thread(target=race, args=(2000 + i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(wins), 1)

    def test_dispatch_claim_complete_and_forged_token(self):
        t = self.create(BOT2, "查港股收盘")
        claimed = bus.claim(CFG, BOT2, 5)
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
        first = bus.claim(CFG, BOT3, 5)
        self.assertEqual(len(first["tasks"]), 1)
        self.assertEqual(bus.claim(CFG, BOT3, 5)["tasks"], [])
        self.q("UPDATE bot_tasks SET claimed_at = unixepoch() - 601 WHERE id=?",
               [t["task_id"]])
        second = bus.claim(CFG, BOT3, 5)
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
            claimed = bus.claim(CFG, BOT2, 5)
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
            claimed = bus.claim(CFG, bot, 5)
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
        self.q("INSERT INTO updates (update_id, chat_id, chat_type, user_id,"
               " payload, status, received_at)"
               " VALUES (7001, 111, 'private', 111, '{}', 'pending', unixepoch())")
        self.assertEqual(len(queue.claim(CFG, 10)["rows"]), 1)
        self.assertEqual(len(queue.claim(CFG, 10)["rows"]), 0)
        self.q("UPDATE updates SET claimed_at = unixepoch() - 601 WHERE update_id=7001")
        self.assertEqual(len(queue.claim(CFG, 10)["rows"]), 1)


if __name__ == "__main__":
    unittest.main()
