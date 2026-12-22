"""Regression tests for real bug fixes and 10-bot scaling optimizations across
the gateway, hook script, and CLI tools. No external network."""
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import muse_telegram_gateway as gateway
from muse_telegram_gateway import poller as poller_mod
from muse_telegram_gateway import telegram as tg_transport

gateway_api = load("gateway_api_opt", "tools/gateway_api.py")
bus_cli = load("bus_opt", "tools/bus.py")
doctor = load("doctor_opt", "tools/doctor.py")
tg_cli = load("tg_opt", "tools/tg.py")

OWNER, MEMBER = 111, 222
BOT1, BOT2 = 1001, 1002
TOKEN_A, TOKEN_B = "tok-a", "tok-b"
NOW = 1_700_000_000


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def make_raw_cfg(db_path, instant_ack=False, bus_cross_client=True):
    return {
        "listen": {"host": "127.0.0.1", "port": 0},
        "db_path": db_path,
        "bus_cross_client": bus_cross_client,
        "clients": [
            {"client_id": "client-a", "token_sha256": sha(TOKEN_A),
             "bots": [{"bot_id": BOT1, "username": "bot_one",
                       "bot_token": "111:secret-token-a", "owner_ids": [OWNER],
                       "allowed_ids": [MEMBER], "partner_bot_ids": [BOT2],
                       "instant_ack": instant_ack}]},
            {"client_id": "client-b", "token_sha256": sha(TOKEN_B),
             "bots": [{"bot_id": BOT2, "username": "bot_two",
                       "bot_token": "222:secret-token-b", "owner_ids": [OWNER],
                       "partner_bot_ids": [BOT1],
                       "instant_ack": instant_ack}]},
        ],
    }


def msg_update(update_id, user_id=OWNER, chat_id=OWNER, chat_type="private",
               text="hi", date=NOW, **extra):
    msg = {"message_id": update_id if isinstance(update_id, int) else 1,
           "date": date, "chat": {"id": chat_id, "type": chat_type},
           "from": {"id": user_id, "is_bot": False}, "text": text}
    msg.update(extra)
    return {"update_id": update_id, "message": msg}


class GatewayAndMultiBotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = [NOW]
        self.ack_delay = 0.0
        self.calls = []
        self.batches = []

        def transport(bot_token, method, params, timeout):
            self.calls.append((bot_token, method, params))
            if method == "getUpdates":
                return {"ok": True,
                        "result": self.batches.pop(0) if self.batches else []}
            if method == "sendMessage":
                if self.ack_delay:
                    time.sleep(self.ack_delay)
                return {"ok": True, "result": {"message_id": 7777}}
            return {"ok": True, "result": True}

        self.cfg = gateway.parse_config(
            make_raw_cfg(os.path.join(self.tmp.name, "gw.db"),
                         instant_ack=True))
        self.gw = gateway.Gateway(self.cfg, transport=transport,
                                  now_fn=lambda: self.clock[0])
        self.bot1 = self.cfg.bot(BOT1)
        self.bot2 = self.cfg.bot(BOT2)
        self.client_a = self.cfg.client("client-a")
        self.client_b = self.cfg.client("client-b")

    def tearDown(self):
        self.gw.close()
        self.tmp.cleanup()

    def test_instant_ack_skips_redundant_chat_action_and_forwards_per_bot(self):
        # Whoever is @mentioned gets queued and acked independently;
        # no cross-bot coupling in the gateway, and no redundant pre-ack sendChatAction.
        multi = msg_update(
            1, chat_id=-100, chat_type="supergroup",
            text="@bot_one ask @bot_two please",
            entities=[
                {"type": "mention", "offset": 0, "length": 8},
                {"type": "mention", "offset": 13, "length": 8},
            ])
        self.gw.ingest_update(self.bot1, multi)
        self.gw.ingest_update(self.bot2, multi)
        r_a = self.gw.claim(self.client_a, 5, BOT1)["rows"][0]
        r_b = self.gw.claim(self.client_b, 5, BOT2)["rows"][0]
        self.assertEqual(r_a["ack_message_id"], 7777)
        self.assertEqual(r_b["ack_message_id"], 7777)
        self.assertFalse(any(m == "sendChatAction" for _, m, _ in self.calls))

    def test_poll_once_batches_roles_and_commits_once(self):
        role_loads = 0
        orig_load = self.gw.load_roles

        def counting_load(bot):
            nonlocal role_loads
            role_loads += 1
            return orig_load(bot)

        self.gw.load_roles = counting_load
        # Mix of 15 admitted + 15 skipped group updates in one poll batch
        batch = []
        for i in range(1, 16):
            batch.append(msg_update(i, text=f"m{i}"))
        for i in range(16, 31):
            batch.append(msg_update(i, chat_id=-100, chat_type="supergroup",
                                    text="undirected chatter"))
        self.batches.append(batch)
        self.assertEqual(self.gw.poll_once(self.bot1), 30)
        self.assertEqual(role_loads, 1)
        self.assertEqual(self.gw.peek(self.client_a, BOT1)["pending"], 15)
        self.assertEqual(self.gw.bot_offset(self.bot1), 31)

    def test_reset_row_gets_fresh_monotonic_seq_and_edit_date(self):
        self.gw.ingest_update(self.bot1, msg_update(1000, date=NOW))
        self.gw.ingest_update(self.bot1, msg_update(1001, date=NOW))
        p1 = self.gw.peek(self.client_a, BOT1)
        self.assertEqual(p1["max_seq"], 2)

        self.clock[0] += 7 * 86400
        res = self.gw.ingest_update(
            self.bot1, msg_update(1000, text="reused", date=self.clock[0]))
        self.assertEqual(res["inserted"], 1)
        self.assertTrue(res.get("reset"))
        p2 = self.gw.peek(self.client_a, BOT1)
        self.assertGreater(p2["max_seq"], p1["max_seq"])

        self.clock[0] += 7 * 86400
        edited = {
            "update_id": 1001,
            "edited_message": {
                "message_id": 1001, "date": NOW, "edit_date": self.clock[0],
                "chat": {"id": OWNER, "type": "private"},
                "from": {"id": OWNER, "is_bot": False}, "text": "edited",
            },
        }
        self.assertTrue(self.gw.ingest_update(self.bot1, edited).get("reset"))

    def test_bounded_ack_pool_spawns_on_busy_worker_and_clean_shutdown(self):
        # 2 messages arriving while worker 1 is busy must run in parallel
        # (spawning worker 2 immediately), not queue serially behind worker 1.
        self.ack_delay = 0.25
        t0 = time.monotonic()
        self.gw.ingest_update(self.bot1, msg_update(1))
        time.sleep(0.03)  # let worker 1 pop message 1 so queue len drops to 0
        self.gw.ingest_update(self.bot2, msg_update(1))
        self.gw.claim(self.client_a, 5, BOT1)
        self.gw.claim(self.client_b, 5, BOT2)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(self.gw._ack_workers, 2)
        self.assertLess(elapsed, 0.45)  # parallel (~0.28s), not serial (~0.53s)

        self.ack_delay = 0.04
        for i in range(2, 25):
            self.gw.ingest_update(self.bot1, msg_update(i))
        self.assertLessEqual(self.gw._ack_workers, poller_mod.MAX_ACK_WORKERS)
        self.gw.close()
        time.sleep(0.08)

    def test_bus_report_watermarks_failed_report_unreported_filter_touch_and_peers(self):
        # 1. Peers endpoint respects bus_cross_client
        peers = self.gw.bus_peers(self.client_a)["bots"]
        self.assertEqual([p["bot_id"] for p in peers], [BOT1, BOT2])

        # 2. Task touch renews lease
        t1 = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1, "long")["task_id"]
        c1 = self.gw.bus_claim(self.client_b, BOT2, 5)
        self.clock[0] += 500
        self.assertTrue(
            self.gw.bus_touch(self.client_b, t1, c1["claim_token"])["ok"])
        self.clock[0] += 500  # 1000s since claim, 500s since touch -> still owned!
        self.assertEqual(self.gw.bus_claim(self.client_b, BOT2, 5)["tasks"], [])
        self.gw.bus_complete(self.client_b, t1, c1["claim_token"], "ok1")

        # 3. Ack t1, then create t2 and fail it 3 times -> terminal 'failed'
        #    must wake assigner via done_unreported and be ackable + filterable!
        self.assertTrue(self.gw.bus_ack_report(self.client_a, t1)["ok"])
        t2 = self.gw.bus_create(self.client_a, BOT1, BOT2, -100, 1, "flaky")["task_id"]
        for _ in range(gateway.MAX_ATTEMPTS):
            self.clock[0] += 10
            tok = self.gw.bus_claim(self.client_b, BOT2, 5)["claim_token"]
            self.gw.bus_fail(self.client_b, t2, tok, "boom")

        peek_a = self.gw.peek(self.client_a, BOT1)
        self.assertEqual(peek_a["bus"]["done_unreported"], 1)
        self.assertEqual(peek_a["bus"]["max_report_id"], t2)
        self.assertEqual(peek_a["bus"]["max_report_at"], self.clock[0])

        # unreported_only excludes already-acked t1 and returns only un-acked t2 (with claimed_at)
        unrep = self.gw.bus_list(self.client_a, BOT1, "assigner",
                                 unreported_only=True)["tasks"]
        self.assertEqual([r["id"] for r in unrep], [t2])
        self.assertEqual(unrep[0]["status"], "failed")
        self.assertIsNotNone(unrep[0]["claimed_at"])

        # ack-report works on terminal failed task and clears done_unreported
        self.assertTrue(self.gw.bus_ack_report(self.client_a, t2)["ok"])
        self.assertEqual(self.gw.peek(self.client_a, BOT1)["bus"]["done_unreported"], 0)
        self.assertEqual(
            self.gw.bus_list(self.client_a, BOT1, "assigner",
                             unreported_only=True)["tasks"], [])


class TenBotScaleAndHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        clients = [
            {"client_id": f"muse-{i}", "token_sha256": sha(f"tok-{i}"),
             "bots": [{"bot_id": 1000 + i, "username": f"bot_{i}",
                       "bot_token": f"{i}:tok", "owner_ids": [OWNER],
                       "partner_bot_ids": [1000 + j for j in range(10) if j != i],
                       "instant_ack": True}]}
            for i in range(10)
        ]
        cfg = gateway.parse_config({
            "listen": {"host": "127.0.0.1", "port": 0},
            "db_path": os.path.join(self.tmp.name, "gw10.db"),
            "clients": clients,
        })
        self.gw = gateway.Gateway(cfg, transport=lambda *a: {"ok": True, "result": []})
        self.httpd = gateway.make_server(self.gw)
        self.port = self.httpd.server_address[1]
        threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.05),
            daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.gw.close()
        self.tmp.cleanup()

    def test_ten_concurrent_hooks_peek_quiet_logs_and_bus_cli(self):
        # 200 OK /peek and /health must NOT spam INFO logs
        records = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append((record.levelno, record.getMessage()))

        logger = logging.getLogger("gateway")
        handler = ListHandler(level=logging.INFO)
        logger.addHandler(handler)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def poll_client(i):
                url = f"{self.base}/peek?client_id=muse-{i}&bot_id={1000 + i}"
                with opener.open(url, timeout=5) as r:
                    return json.loads(r.read())["ok"]

            results = []
            threads = [threading.Thread(target=lambda idx=i: results.append(poll_client(idx)))
                       for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(results, [True] * 10)
            info_msgs = [m for _, m in records]
            self.assertFalse(any("/peek" in m for m in info_msgs), info_msgs)
        finally:
            logger.removeHandler(handler)

        # CLI bus.py peers / touch / list --unreported over HTTP
        tok_path = os.path.join(self.tmp.name, "tok0")
        with open(tok_path, "w", encoding="utf-8") as fh:
            fh.write("tok-0")
        cfg_path = os.path.join(self.tmp.name, "cfg0.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"gateway_base_url": self.base, "client_id": "muse-0",
                       "bot_id": 1000, "client_token_file": tok_path}, fh)

        def run_bus(*argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = bus_cli.main(["--config", cfg_path, *argv])
            return rc, json.loads(buf.getvalue())

        rc, peers = run_bus("peers")
        self.assertEqual(rc, 0)
        self.assertEqual(len(peers["bots"]), 10)

        rc, created = run_bus("create", "--from-bot", "1000",
                              "--to-bot", "1007", "--task", "check")
        self.assertEqual(rc, 0)
        rc, listed = run_bus("list", "--bot-id", "1000",
                             "--as", "assigner", "--unreported")
        self.assertEqual(rc, 0)
        self.assertEqual([t["id"] for t in listed["tasks"]], [created["task_id"]])

    def test_duplicate_content_length_and_transport_fixes(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(
                b"POST /api/claim HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: bearer tok-0\r\n"
                b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}")
            chunks = []
            while True:
                c = s.recv(4096)
                if not c:
                    break
                chunks.append(c)
            resp = b"".join(chunks)
        self.assertIn(b"duplicate_content_length", resp)

        def fake_url_err(req, timeout=None):
            raise urllib.error.URLError("failed on tok123")

        with mock.patch.object(tg_transport.urllib.request, "urlopen", fake_url_err):
            with self.assertRaises(gateway.TelegramError) as ctx:
                tg_transport.default_transport("tok123", "getMe", {}, 5)
        self.assertNotIn("tok123", str(ctx.exception))


class HookFixesTest(unittest.TestCase):
    def run_hook(self, peek, state=None, config_override=None,
                 raw_state_text=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", tmp]))
        home = os.path.join(tmp, "home")
        bindir = os.path.join(tmp, "bin")
        os.makedirs(os.path.join(home, "hooks", "state"))
        os.makedirs(os.path.join(home, "cfgdir"))
        os.makedirs(bindir)
        cfg_real = os.path.join(home, "cfgdir", "config.json")
        with open(cfg_real, "w", encoding="utf-8") as fh:
            json.dump({"gateway_base_url": "https://bridge.example.com",
                       "client_id": "c1", "bot_id": BOT1}, fh)
        peek_path = os.path.join(tmp, "peek.json")
        with open(peek_path, "w", encoding="utf-8") as fh:
            json.dump(peek, fh)
        with open(os.path.join(bindir, "curl"), "w") as fh:
            fh.write('#!/bin/sh\ncat "$PEEK_JSON"\n')
        os.chmod(os.path.join(bindir, "curl"), 0o755)
        runtime = os.path.join(tmp, "runtime.sh")
        with open(runtime, "w") as fh:
            fh.write('log() { :; }\n'
                     'silent() { echo "SILENT $1"; }\n'
                     'wake() { echo "WAKE $1"; }\n')
        state_path = os.path.join(home, "hooks", "state",
                                  "telegram-queue-default.json")
        if raw_state_text is not None:
            with open(state_path, "w", encoding="utf-8") as fh:
                fh.write(raw_state_text)
        elif state is not None:
            with open(state_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
        env = {**os.environ, "HOME": home,
               "PATH": bindir + ":" + os.environ["PATH"],
               "HATCH_HOOK_RUNTIME": runtime,
               "TELEGRAM_BRIDGE_CONFIG": config_override or cfg_real,
               "TELEGRAM_BRIDGE_NAME": "default",
               "PEEK_JSON": peek_path,
               "HATCH_HOOK_DRY_RUN": "0"}
        proc = subprocess.run(
            ["bash", os.path.join(ROOT, "hook", "telegram-queue.sh")],
            capture_output=True, text=True, env=env, timeout=20)
        new_state = None
        if os.path.exists(state_path):
            try:
                with open(state_path) as fh:
                    new_state = json.load(fh)
            except ValueError:
                pass
        return proc, new_state

    def make_peek(self, **kw):
        p = {"ok": True, "pending": 0, "stale_processing": 0,
             "max_seq": 0, "oldest_received_at": None, "epoch": "e1",
             "bus": {"pending_tasks": 0, "stale_tasks": 0,
                     "done_unreported": 0, "max_task_id": 0,
                     "max_report_id": 0, "max_report_at": 0}}
        p.update(kw)
        return p

    def test_bus_report_wakes_immediately_and_handles_out_of_order(self):
        state = {"last_waked_max": 0, "last_waked_task_id": 0,
                 "last_waked_report_id": 0, "last_waked_report_at": 0,
                 "last_wake_at": int(time.time()) - 30, "epoch": "e1"}
        peek1 = self.make_peek(bus={"pending_tasks": 0, "stale_tasks": 0,
                                    "done_unreported": 1, "max_task_id": 0,
                                    "max_report_id": 6, "max_report_at": 100})
        proc, state1 = self.run_hook(peek1, state=state)
        self.assertIn("WAKE telegram_bus_report", proc.stdout)

        state1["last_wake_at"] = int(time.time()) - 30
        proc, _ = self.run_hook(peek1, state=state1)
        self.assertIn("SILENT", proc.stdout)

        peek2 = self.make_peek(bus={"pending_tasks": 0, "stale_tasks": 0,
                                    "done_unreported": 1, "max_task_id": 0,
                                    "max_report_id": 5, "max_report_at": 120})
        proc, state2 = self.run_hook(peek2, state=state1)
        self.assertIn("WAKE telegram_bus_report", proc.stdout)
        self.assertEqual(state2["last_waked_report_at"], 120)
        self.assertEqual(state2["last_waked_report_id"], 6)

    def test_tilde_config_and_monotonic_watermarks_and_corrupt_state(self):
        peek = self.make_peek(pending=1, max_seq=4)
        proc, _ = self.run_hook(peek, config_override="~/cfgdir/config.json")
        self.assertIn("WAKE", proc.stdout)

        state = {"last_waked_max": 42, "last_waked_task_id": 0,
                 "last_waked_report_id": 0, "last_waked_report_at": 0,
                 "last_wake_at": int(time.time()) - 30, "epoch": "e1"}
        peek_bus = self.make_peek(bus={"pending_tasks": 1, "stale_tasks": 0,
                                       "done_unreported": 0, "max_task_id": 7,
                                       "max_report_id": 0, "max_report_at": 0})
        proc, new_state = self.run_hook(peek_bus, state=state)
        self.assertIn("WAKE telegram_bus_task", proc.stdout)
        self.assertEqual(new_state["last_waked_max"], 42)

        proc, _ = self.run_hook(self.make_peek(), raw_state_text="{corrupt")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("SILENT", proc.stdout)


class CliToolsFixesTest(unittest.TestCase):
    def test_tilde_expansion_doctor_409_boundary_and_tg_helpers(self):
        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "cfg.json"), "w", encoding="utf-8") as fh:
                json.dump({"gateway_base_url": "https://bridge.example.com",
                           "client_id": "c1"}, fh)
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(gateway_api.load_cfg("~/cfg.json")["client_id"], "c1")

        fake_status = {"ok": True, "bots": [{
            "bot_id": BOT1, "last_poll_at": NOW, "next_offset": 5,
            "last_error": "network error: connect port 4090 failed"}]}
        with mock.patch.object(doctor.gateway_api, "request",
                               return_value=fake_status):
            _, ok, detail = doctor.check_poller_status({"bot_id": BOT1}, now=NOW)
        self.assertTrue(ok, detail)

        self.assertEqual(tg_cli.coerce_chat_id("--123"), "--123")
        chunks = tg_cli.split_text(" " * 5000 + "tail", limit=100)
        self.assertEqual(chunks, ["tail"])
        with mock.patch.object(tg_cli, "_open",
                               side_effect=urllib.error.URLError("down")):
            with mock.patch.dict(os.environ, {"BOT_TOKEN": "1:fake"}):
                self.assertFalse(tg_cli.call("getMe")["ok"])


if __name__ == "__main__":
    unittest.main()
