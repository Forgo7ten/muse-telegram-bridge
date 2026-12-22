"""Per-bot getUpdates long-pollers and update ingestion.

Mixin composed into Gateway; relies on self.transport / self.lock /
self.now / self.stop_event / self.pollers / self.load_roles.
"""
import json
import logging
import threading

from .admission import admission_skip, message_of, qualifies_for_ack
from .telegram import TelegramError

log = logging.getLogger("gateway")

POLL_TIMEOUT = 25         # getUpdates long-poll seconds
ALLOWED_UPDATES = ["message", "edited_message", "callback_query"]
RESET_WINDOW_SECS = 6 * 86400   # update_id reset detection window
MAX_ACK_WORKERS = 16
MAX_ACK_QUEUE = 64


def _valid_update_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class PollerMixin:
    # -- ingestion ---------------------------------------------------------

    def ingest_update(self, bot, update):
        """Filter and enqueue one Telegram update.
        Returns {"inserted": 0|1, "skipped": reason|None}."""
        if not _valid_update_id(update.get("update_id")):
            return {"inserted": 0, "skipped": "no_update_id"}
        batch_ctx = getattr(self._tls, "batch_ctx", None)
        roles = batch_ctx[0] if batch_ctx is not None else self.load_roles(bot)
        skip = admission_skip(update, bot, roles)
        if skip:
            if batch_ctx is None:
                self._touch_last_update(bot)
            return {"inserted": 0, "skipped": skip}
        msg = message_of(update) or {}
        chat = msg.get("chat") or {}
        callback = update.get("callback_query")
        sender = (callback.get("from") if callback else msg.get("from")) or {}
        will_ack = bot.instant_ack and qualifies_for_ack(update)
        chat_id = chat.get("id")
        user_id = sender.get("id")
        payload = json.dumps(update, ensure_ascii=False)
        inserted = 0
        reset = False
        with self.lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO updates (client_id, bot_id, update_id,"
                " chat_id, chat_type, user_id, payload, status, received_at,"
                " ack_pending)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (bot.client_id, bot.bot_id, update["update_id"],
                 chat_id, chat.get("type"), user_id, payload, self.now(),
                 1 if will_ack else 0))
            inserted = cur.rowcount
            if not inserted:
                inserted, reset = self._maybe_reset_row(
                    bot, update, msg, chat, chat_id, user_id, payload,
                    will_ack)
            if batch_ctx is None:
                self._upsert_last_update(bot)
                self.db.commit()
        # Instant ack only for a genuinely new row (retries never
        # double-ack), and never on the poll path: a bounded worker
        # pool sends it while ack_pending marks the row until it settles.
        if inserted == 1 and will_ack:
            if batch_ctx is not None:
                batch_ctx[1].append((bot, update))
            elif not self._enqueue_ack(bot, update):
                self._clear_ack_pending(bot, update)
        result = {"inserted": inserted, "skipped": None}
        if reset:
            result["reset"] = True
        return result

    def _enqueue_ack(self, bot, update):
        with self._ack_q_cond:
            if self._closed or len(self._ack_queue) >= MAX_ACK_QUEUE:
                return False
            self._ack_queue.append((bot, update))
            if self._ack_idle == 0 and self._ack_workers < MAX_ACK_WORKERS:
                self._ack_workers += 1
                threading.Thread(
                    target=self._ack_worker_loop,
                    name=f"ack-worker-{self._ack_workers}",
                    daemon=True).start()
            self._ack_q_cond.notify()
            return True

    def _ack_worker_loop(self):
        while True:
            with self._ack_q_cond:
                self._ack_idle += 1
                try:
                    while not self._ack_queue and not self._closed:
                        self._ack_q_cond.wait()
                finally:
                    self._ack_idle -= 1
                if self._closed:
                    return
                bot, update = self._ack_queue.popleft()
            self._instant_ack_guarded(bot, update)

    def _upsert_last_update(self, bot):
        self.db.execute(
            "INSERT INTO bot_state (bot_id, last_update_at) VALUES (?, ?)"
            " ON CONFLICT(bot_id) DO UPDATE"
            " SET last_update_at=excluded.last_update_at",
            (bot.bot_id, self.now()))

    def _touch_last_update(self, bot):
        with self.lock:
            if self._db_closed:
                return
            self._upsert_last_update(bot)
            self.db.commit()

    def _maybe_reset_row(self, bot, update, msg, chat, chat_id, user_id,
                         payload, will_ack):
        """update_id collision: Telegram can restart a bot's update_id
        sequence after a long idle gap. If the colliding update's
        message/edit date is >6 days newer than the stored row, it is
        a new message reusing the id: delete and re-insert so SQLite
        assigns a fresh monotonic seq (needed by /peek max_seq and
        claim ORDER BY seq). Caller holds the lock.
        Returns (inserted, reset)."""
        row = self.db.execute(
            "SELECT received_at FROM updates WHERE bot_id=? AND update_id=?",
            (bot.bot_id, update["update_id"])).fetchone()
        if row is None:
            return 0, False
        date = max(msg.get("edit_date") or 0, msg.get("date") or 0)
        if date - row["received_at"] <= RESET_WINDOW_SECS:
            return 0, False
        log.warning(
            "bot %s update_id %s reused after >6d gap; resetting row",
            bot.bot_id, update["update_id"])
        self.db.execute(
            "DELETE FROM updates WHERE bot_id=? AND update_id=?",
            (bot.bot_id, update["update_id"]))
        self.db.execute(
            "INSERT INTO updates (client_id, bot_id, update_id,"
            " chat_id, chat_type, user_id, payload, status, received_at,"
            " ack_pending)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (bot.client_id, bot.bot_id, update["update_id"],
             chat_id, chat.get("type"), user_id, payload, self.now(),
             1 if will_ack else 0))
        return 1, True

    def _instant_ack_guarded(self, bot, update):
        try:
            self._instant_ack(bot, update)
        except Exception as exc:  # best effort only
            log.warning("instant ack failed bot=%s: %s", bot.bot_id, exc)
            self._clear_ack_pending(bot, update)

    def _clear_ack_pending(self, bot, update, ack_id=None):
        with self._ack_cond:
            if self._db_closed:
                return
            if ack_id is not None:
                self.db.execute(
                    "UPDATE updates SET ack_message_id=?, ack_pending=0"
                    " WHERE bot_id=? AND update_id=?",
                    (ack_id, bot.bot_id, update["update_id"]))
            else:
                self.db.execute(
                    "UPDATE updates SET ack_pending=0"
                    " WHERE bot_id=? AND update_id=?",
                    (bot.bot_id, update["update_id"]))
            self.db.commit()
            self._ack_cond.notify_all()

    def _instant_ack(self, bot, update):
        msg = update["message"]
        ack = self.transport(bot.bot_token, "sendMessage", {
            "chat_id": msg["chat"]["id"],
            "text": "收到，正在处理…",
            "reply_parameters": {"message_id": msg["message_id"]},
        }, 5)
        self._clear_ack_pending(bot, update, ack["result"]["message_id"])

    # -- getUpdates pollers --------------------------------------------------

    def bot_offset(self, bot):
        with self.lock:
            row = self.db.execute(
                "SELECT next_offset FROM bot_state WHERE bot_id=?",
                (bot.bot_id,)).fetchone()
        return row["next_offset"] if row else 0

    def _bot_state(self, bot):
        with self.lock:
            return self.db.execute(
                "SELECT next_offset, last_poll_at, last_error, last_update_at"
                " FROM bot_state WHERE bot_id=?", (bot.bot_id,)).fetchone()

    def poll_once(self, bot):
        """One getUpdates round. The offset advances only after the
        whole batch is processed, so a crash mid-batch replays it
        (dedupe on (bot_id, update_id) absorbs the replay). One bad
        update never sinks the batch; a malformed response raises
        TelegramError and leaves the offset untouched."""
        state = self._bot_state(bot)
        offset = state["next_offset"] if state else 0
        last_update_at = state["last_update_at"] if state else None
        # After >6 idle days Telegram may have restarted update_ids
        # below our offset; probe from 0 so reused ids are seen, and
        # let the probe batch's offset roll back to its own max+1.
        probing = bool(offset > 0 and last_update_at
                       and self.now() - last_update_at > RESET_WINDOW_SECS)
        body = self.transport(bot.bot_token, "getUpdates", {
            "offset": 0 if probing else offset,
            "timeout": POLL_TIMEOUT,
            "allowed_updates": ALLOWED_UPDATES,
        }, POLL_TIMEOUT + 10)
        if not isinstance(body.get("result"), list):
            raise TelegramError(0, "getUpdates response has no result list")
        if self._db_closed:
            return 0
        updates = body["result"]
        valid_ids = [u["update_id"] for u in updates
                     if isinstance(u, dict)
                     and _valid_update_id(u.get("update_id"))]
        pending_acks = []
        with self.lock:
            if self._db_closed:
                return 0
            if updates:
                self._tls.batch_ctx = (self.load_roles(bot), pending_acks)
                try:
                    for update in updates:
                        try:
                            self.ingest_update(bot, update)
                        except Exception as exc:  # isolate: skip it, keep batch
                            log.warning(
                                "bot %s ingest failed, skipping update: %s",
                                bot.bot_id, exc)
                finally:
                    self._tls.batch_ctx = None
            if valid_ids:
                next_offset = max(valid_ids) + 1
                if not probing:
                    next_offset = max(next_offset, offset)
                now = self.now()
                self.db.execute(
                    "UPDATE bot_state SET next_offset=?, last_poll_at=?,"
                    " last_error=NULL, last_update_at=? WHERE bot_id=?",
                    (next_offset, now, now, bot.bot_id))
            else:
                # No usable id (empty batch, or only malformed ids):
                # record the poll, never move the offset blindly.
                self.db.execute(
                    "UPDATE bot_state SET last_poll_at=?, last_error=NULL"
                    " WHERE bot_id=?", (self.now(), bot.bot_id))
            self.db.commit()
        for ack_bot, ack_upd in pending_acks:
            if not self._enqueue_ack(ack_bot, ack_upd):
                self._clear_ack_pending(ack_bot, ack_upd)
        return len(updates)

    def _record_poll_error(self, bot, error):
        with self.lock:
            if self._db_closed:
                return
            self.db.execute(
                "UPDATE bot_state SET last_error=? WHERE bot_id=?",
                (str(error)[:500], bot.bot_id))
            self.db.commit()

    def poll_loop(self, bot):
        backoff = 1
        while not self.stop_event.is_set():
            try:
                self.poll_once(bot)
                backoff = 1
                continue
            except Exception as exc:  # keep the poller alive
                if self.stop_event.is_set():
                    break
                self._record_poll_error(bot, exc)
                wait = backoff
                if isinstance(exc, TelegramError) and exc.status == 429 \
                        and exc.retry_after:
                    wait = min(exc.retry_after, 300)
                    log.warning("bot %s rate limited (429), retry in %ss",
                                bot.bot_id, wait)
                elif isinstance(exc, TelegramError) and exc.status == 409:
                    log.error(
                        "bot %s (@%s): getUpdates 409 Conflict - a webhook "
                        "is still set (or another poller is running). "
                        "Delete it first: tools/tg.py delete-webhook "
                        "(gateway does not delete webhooks automatically). "
                        "Retrying in %ss.", bot.bot_id, bot.username, wait)
                else:
                    log.warning("bot %s poll error: %s (retry in %ss)",
                                bot.bot_id, exc, wait)
                self.stop_event.wait(wait)
                backoff = min(backoff * 2, 60)

    def start_pollers(self):
        for bot in self.config.bots:
            thread = threading.Thread(
                target=self.poll_loop, args=(bot,),
                name=f"poller-{bot.bot_id}", daemon=True)
            thread.start()
            self.pollers.append(thread)
        self.start_cleanup_thread()
