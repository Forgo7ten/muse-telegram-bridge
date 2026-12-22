"""VPS gateway for the Muse telegram bridge (Python stdlib only).

One always-on process on your VPS:

    Telegram bots --getUpdates (long poll, one thread per bot)--> gateway
    gateway --SQLite queue (WAL)--> Muse hook polls /peek (counts only)
    agent wakes -> claims rows over the authenticated HTTP API ->
    replies via the Telegram Bot API directly (tools/tg.py) -> done/fail

Trust model (read docs/vps.md before deploying):
  - The gateway config holds every bot token (needed for getUpdates)
    and the queue stores message plaintext. Whoever controls the VPS
    controls every bot and sees every queued message.
  - Each Muse ("client") authenticates with its own bearer token;
    only the token's sha256 is stored here. A client can only claim,
    inspect, and maintain the allowlist of its own bots.
  - /peek is public but counts-only (the Muse hook
    runs without secrets); they reveal queue depth, never content.
  - TLS is terminated by a reverse proxy (see vps/Caddyfile.example);
    this process binds 127.0.0.1 by default and speaks plain HTTP.

Usage:
  muse-telegram-gateway --config /etc/muse-telegram-gateway/config.json
"""
import argparse
from collections import deque
import logging
import os
import signal
import sqlite3
import sys
import threading
import time

from .bus import BusMixin
from .config import load_config
from .http_api import make_server
from .poller import PollerMixin
from .store import StoreMixin, init_schema
from .telegram import TelegramError, default_transport

log = logging.getLogger("gateway")

CLEANUP_INTERVAL_SECS = 3600


class Gateway(StoreMixin, BusMixin, PollerMixin):
    """Queue + bus + pollers + HTTP API over one SQLite database.

    A single connection guarded by a lock: volume is a handful of
    hooks polling counts and occasional claims, so serialization is
    cheap and makes claim atomicity trivially correct.
    """

    def __init__(self, config, transport=None, now_fn=None):
        self.config = config
        self.transport = transport or default_transport
        self.now_fn = now_fn or (lambda: int(time.time()))
        self.lock = threading.RLock()
        self._ack_cond = threading.Condition(self.lock)
        self._ack_queue = deque()
        self._ack_q_cond = threading.Condition()
        self._ack_workers = 0
        self._ack_idle = 0
        self._tls = threading.local()
        self.stop_event = threading.Event()
        self.pollers = []
        self.cleanup_thread = None
        self.httpd = None
        self.epoch = None
        self._closed = False
        self._db_closed = False
        if config.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(config.db_path))
            os.makedirs(parent, exist_ok=True)
        self.db = sqlite3.connect(config.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            with self.lock:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=FULL")
                self.db.execute("PRAGMA busy_timeout=5000")
                self.epoch = init_schema(self.db)
                for bot in config.bots:
                    self.db.execute(
                        "INSERT OR IGNORE INTO bot_state (bot_id) VALUES (?)",
                        (bot.bot_id,))
                self._reconcile_clients_locked()
                self.db.commit()
        except Exception:
            self._db_closed = True
            self.db.close()
            raise
        self._chmod_db_files()

    def _reconcile_clients_locked(self):
        """Startup reconciliation: queued rows follow the current
        bot->client mapping (a bot moved between clients takes its
        queue with it). Pending rows of bots no longer configured
        are kept, with a warning naming the orphan bot_ids."""
        # No ack thread survives a restart: a leftover ack_pending
        # would only make claim() wait out its grace period.
        self.db.execute(
            "UPDATE updates SET ack_pending=0 WHERE ack_pending<>0")
        for bot in self.config.bots:
            self.db.execute(
                "UPDATE updates SET client_id=? WHERE bot_id=?"
                " AND client_id<>?",
                (bot.client_id, bot.bot_id, bot.client_id))
        known = [bot.bot_id for bot in self.config.bots]
        marks = ",".join("?" * len(known))
        rows = self.db.execute(
            "SELECT DISTINCT bot_id FROM updates"
            f" WHERE status='pending' AND bot_id NOT IN ({marks})"
            " ORDER BY bot_id", known).fetchall()
        orphans = [row["bot_id"] for row in rows]
        if orphans:
            log.warning(
                "pending updates for unconfigured bot_id(s) %s kept in "
                "queue (bot removed from config?)", orphans)

    def _chmod_db_files(self):
        # The queue holds message plaintext: owner-only on DB and its
        # WAL/SHM sidecars.
        if self.config.db_path == ":memory:":
            return
        for suffix in ("", "-wal", "-shm"):
            path = self.config.db_path + suffix
            if os.path.exists(path):
                os.chmod(path, 0o600)

    def now(self):
        return int(self.now_fn())

    # -- bot identity verification ----------------------------------------

    def verify_bots(self):
        """getMe every configured bot before polling. An id/username
        mismatch fails closed (raises); a network error (status 0)
        only warns, so a Telegram outage cannot brick startup."""
        if not self.config.verify_bots:
            return True
        for bot in self.config.bots:
            try:
                body = self.transport(bot.bot_token, "getMe", {}, 5)
            except TelegramError as exc:
                if exc.status == 0:
                    log.warning(
                        "bot %s (@%s): getMe unreachable (%s); "
                        "continuing without verification",
                        bot.bot_id, bot.username, exc)
                    continue
                raise
            result = body["result"]
            actual_id = result["id"]
            actual_username = result["username"]
            if actual_id != bot.bot_id \
                    or actual_username.lower() != bot.username.lower():
                raise RuntimeError(
                    f"bot identity mismatch: config says {bot.bot_id} "
                    f"(@{bot.username}), getMe says {actual_id!r} "
                    f"(@{actual_username}); refusing to start")
        return True

    # -- status -------------------------------------------------------------

    def status(self, client):
        bots = []
        with self.lock:
            for bot in client.bots:
                row = self.db.execute(
                    "SELECT next_offset, last_poll_at, last_error,"
                    " last_update_at FROM bot_state WHERE bot_id=?",
                    (bot.bot_id,)).fetchone()
                bots.append({
                    "bot_id": bot.bot_id,
                    "username": bot.username,
                    "last_poll_at": row["last_poll_at"],
                    "last_error": row["last_error"],
                    "next_offset": row["next_offset"],
                    "last_update_at": row["last_update_at"],
                })
        return {"ok": True, "epoch": self.epoch, "bots": bots}

    # -- background cleanup ---------------------------------------------------

    def start_cleanup_thread(self):
        thread = threading.Thread(
            target=self._cleanup_loop, name="cleanup", daemon=True)
        thread.start()
        self.cleanup_thread = thread
        return thread

    def _cleanup_loop(self):
        while not self.stop_event.wait(CLEANUP_INTERVAL_SECS):
            try:
                result = self.cleanup_all()
                log.info("periodic cleanup: %s", result)
            except Exception as exc:  # keep the thread alive
                log.warning("periodic cleanup failed: %s", exc)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.stop_event.set()
        httpd, self.httpd = self.httpd, None
        if httpd is not None:
            if httpd.serving:
                httpd.shutdown()
            httpd.server_close()
        cleanup = self.cleanup_thread
        if cleanup is not None and cleanup is not threading.current_thread():
            cleanup.join(timeout=5)
        with self._ack_q_cond:
            self._ack_queue.clear()
            self._ack_q_cond.notify_all()
        with self._ack_cond:
            self._db_closed = True
            self._ack_cond.notify_all()
            self.db.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Muse telegram bridge VPS gateway")
    ap.add_argument("--config", required=True, help="gateway config JSON path")
    ap.add_argument("--host", help="override listen.host")
    ap.add_argument("--port", type=int, help="override listen.port")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    gateway = None
    try:
        config = load_config(args.config)
        gateway = Gateway(config)
        gateway.verify_bots()
    except Exception as exc:
        if gateway is not None:
            gateway.close()
        print(f"gateway: cannot start: {exc}", file=sys.stderr)
        return 2
    httpd = make_server(gateway, args.host, args.port)
    gateway.start_pollers()

    def _signal_handler(signum, frame):
        # httpd.shutdown() blocks until serve_forever notices; calling
        # it from the signal handler (main thread, inside
        # serve_forever) would deadlock, so hand it to a thread.
        log.info("received signal %s, shutting down", signum)
        threading.Thread(target=httpd.shutdown, name="shutdown",
                         daemon=True).start()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)
    log.info("gateway listening on %s:%s, %d client(s), %d bot(s)",
             httpd.server_address[0], httpd.server_address[1],
             len(config.clients), len(config.bots))
    try:
        httpd.serve_forever()
    finally:
        gateway.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
