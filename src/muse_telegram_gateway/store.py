"""SQLite queue storage: schema, roles, peek, claim lifecycle,
allowlist. Methods are a mixin composed into Gateway (see gateway.py);
they rely on self.db / self.lock / self.now provided by Gateway."""
import json
import secrets
import time

STALE_SECS = 600          # claim lease
ORCHESTRATION_LEASE_SECS = STALE_SECS
MAX_ATTEMPTS = 3          # attempts before a row turns 'failed'
ACK_WAIT_SECS = 3.0       # claim() grace period for a pending instant ack

SCHEMA = """
CREATE TABLE IF NOT EXISTS updates (
  seq              INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id        TEXT NOT NULL,
  bot_id           INTEGER NOT NULL,
  update_id        INTEGER NOT NULL,
  chat_id          INTEGER,
  chat_type        TEXT,
  user_id          INTEGER,
  payload          TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending',
  received_at      INTEGER NOT NULL,
  claimed_at       INTEGER,
  claim_token      TEXT,
  attempts         INTEGER NOT NULL DEFAULT 0,
  ack_message_id   INTEGER,
  ack_pending      INTEGER NOT NULL DEFAULT 0,
  reply_message_id INTEGER,
  error            TEXT,
  done_at          INTEGER,
  UNIQUE (bot_id, update_id)
);
CREATE INDEX IF NOT EXISTS idx_updates_client_status
  ON updates (client_id, status, seq);
CREATE INDEX IF NOT EXISTS idx_updates_client_bot_status
  ON updates (client_id, bot_id, status, seq);
CREATE INDEX IF NOT EXISTS idx_updates_claim ON updates (claim_token);

CREATE TABLE IF NOT EXISTS allowlist (
  bot_id   INTEGER NOT NULL,
  user_id  INTEGER NOT NULL,
  role     TEXT NOT NULL DEFAULT 'member',
  note     TEXT,
  added_at INTEGER NOT NULL,
  PRIMARY KEY (bot_id, user_id)
);

CREATE TABLE IF NOT EXISTS bot_tasks (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  from_bot       INTEGER NOT NULL,
  to_bot         INTEGER NOT NULL,
  chat_id        INTEGER,
  reply_to       INTEGER,
  task           TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'pending',
  result         TEXT,
  created_at     INTEGER NOT NULL,
  claimed_at     INTEGER,
  claim_token    TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  done_at        INTEGER,
  reported_at    INTEGER,
  origin_user_id INTEGER,
  origin_role    TEXT
);
CREATE INDEX IF NOT EXISTS idx_bot_tasks_to ON bot_tasks (to_bot, status, id);
CREATE INDEX IF NOT EXISTS idx_bot_tasks_from ON bot_tasks (from_bot, status, id);
CREATE INDEX IF NOT EXISTS idx_bot_tasks_claim
  ON bot_tasks (claim_token) WHERE claim_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bot_tasks_unreported
  ON bot_tasks (from_bot, id)
  WHERE status IN ('done','failed') AND reported_at IS NULL;

CREATE TABLE IF NOT EXISTS bot_claims (
  chat_id    INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  bot_id     INTEGER NOT NULL,
  claimed_at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS bot_state (
  bot_id         INTEGER PRIMARY KEY,
  next_offset    INTEGER NOT NULL DEFAULT 0,
  last_poll_at   INTEGER,
  last_error     TEXT,
  last_update_at INTEGER
);

CREATE TABLE IF NOT EXISTS gateway_meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
"""

def init_schema(db):
    """Create tables if needed; return the persistent gateway epoch
    (generated and stored on first use), which the hook uses to
    detect a rebuilt database."""
    db.executescript(SCHEMA)
    row = db.execute(
        "SELECT value FROM gateway_meta WHERE key='epoch'").fetchone()
    if row:
        return row[0]
    epoch = secrets.token_hex(16)
    db.execute("INSERT INTO gateway_meta (key, value) VALUES ('epoch', ?)",
               (epoch,))
    return epoch


class StoreMixin:
    # -- roles ---------------------------------------------------------

    def load_roles(self, bot):
        """Allowlist table merged with config seeds (config seeds win
        over the table). Read fresh per update so
        /allow takes effect immediately."""
        with self.lock:
            rows = self.db.execute(
                "SELECT user_id, role FROM allowlist WHERE bot_id=?",
                (bot.bot_id,)).fetchall()
        roles = {row["user_id"]: row["role"] for row in rows}
        for uid in bot.allowed_ids:
            roles[uid] = "member"
        for uid in bot.partner_bot_ids:
            roles[uid] = "bot"
        for uid in bot.owner_ids:
            roles[uid] = "owner"
        return roles

    # -- counts-only peek (public; hook holds no secrets) ----------------

    def peek(self, client, bot_id=None):
        """Queue counts plus merged bus counts and the gateway epoch,
        so one hook poll sees every kind of pending work. bot_id
        restricts every count to that one bot."""
        bot_filter = " AND bot_id=?" if bot_id is not None else ""
        with self.lock:
            params = [self.now() - STALE_SECS, client.client_id]
            if bot_id is not None:
                params.append(bot_id)
            row = self.db.execute(
                "SELECT"
                " SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending,"
                " SUM(CASE WHEN status='processing' AND claimed_at < ? THEN 1 ELSE 0 END)"
                "   AS stale_processing,"
                " MAX(CASE WHEN status='pending' THEN seq END) AS max_seq,"
                " MIN(CASE WHEN status='pending' THEN received_at END) AS oldest"
                " FROM updates WHERE client_id=?" + bot_filter +
                " AND status IN ('pending','processing')",
                params).fetchone()
            bus = self.bus_peek(client, bot_id)
        # max_seq is the pending max seq: monotonic across all of
        # the client's bots (per-bot update_id is not), so the hook
        # can tell new work arrived by comparing one number.
        return {"ok": True,
                "pending": row["pending"] or 0,
                "stale_processing": row["stale_processing"] or 0,
                "max_seq": row["max_seq"] or 0,
                "oldest_received_at": row["oldest"],
                "epoch": self.epoch,
                "bus": {k: bus[k] for k in ("pending_tasks", "stale_tasks",
                                             "done_unreported",
                                             "max_task_id",
                                             "max_report_id",
                                             "max_report_at")}}

    # -- queue API (authenticated, client-isolated) ----------------------

    def _fail_exhausted_updates(self, client, bot_id, now=None):
        """Rows that already burned MAX_ATTEMPTS attempts (pending, or
        processing with an expired lease) turn 'failed' instead of
        being delivered again. Caller holds the lock."""
        now = self.now() if now is None else now
        bot_filter = " AND bot_id=?" if bot_id is not None else ""
        params = [MAX_ATTEMPTS, client.client_id]
        if bot_id is not None:
            params.append(bot_id)
        params.append(now - STALE_SECS)
        self.db.execute(
            "UPDATE updates SET status='failed', claim_token=NULL,"
            " error=COALESCE(error, 'max_attempts_exceeded')"
            " WHERE attempts>=? AND client_id=?" + bot_filter +
            " AND (status='pending'"
            "      OR (status='processing' AND claimed_at < ?))",
            params)

    def _claim_rows_locked(self, token):
        return self.db.execute(
            "SELECT seq, bot_id, update_id, chat_id, chat_type, user_id,"
            " ack_message_id, ack_pending, attempts, payload"
            " FROM updates WHERE claim_token=? ORDER BY seq",
            (token,)).fetchall()

    def claim(self, client, limit, bot_id=None):
        token = secrets.token_hex(16)
        bot_filter = " AND bot_id=?" if bot_id is not None else ""
        with self._ack_cond:
            now = self.now()
            params = [now, token, client.client_id]
            if bot_id is not None:
                params.append(bot_id)
            params += [now - STALE_SECS, limit]
            self._fail_exhausted_updates(client, bot_id, now)
            self.db.execute(
                "UPDATE updates SET status='processing', claimed_at=?,"
                " claim_token=?, attempts=attempts+1"
                " WHERE seq IN (SELECT seq FROM updates WHERE client_id=?"
                + bot_filter +
                " AND (status='pending'"
                "      OR (status='processing' AND claimed_at < ?))"
                " ORDER BY seq LIMIT ?)", params)
            rows = self._claim_rows_locked(token)
            self.db.commit()
            # An instant ack may still be in flight for a just-claimed row;
            # wait on the condition variable (releases lock while waiting)
            # so the row normally arrives with ack_message_id settled
            # without polling SQLite. On timeout it returns with
            # ack_pending still set, never blocked indefinitely.
            if any(r["ack_pending"] for r in rows):
                deadline = time.monotonic() + ACK_WAIT_SECS
                while any(r["ack_pending"] for r in rows) \
                        and not self._db_closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._ack_cond.wait(timeout=remaining)
                    if self._db_closed:
                        break
                    rows = self._claim_rows_locked(token)
        out = []
        for r in rows:
            row = dict(r)
            row["update"] = json.loads(row.pop("payload"))
            out.append(row)
        return {"ok": True, "claim_token": token, "rows": out}

    def _row_filter(self, client, claim_token, bot_id, update_id=None):
        # bot_id is required: update_id is only unique per bot.
        where = ("client_id=? AND claim_token=? AND bot_id=?"
                 " AND status='processing'")
        params = [client.client_id, claim_token, bot_id]
        if update_id is not None:
            where += " AND update_id=?"
            params.append(update_id)
        return where, params

    def touch(self, client, claim_token, bot_id, update_id=None):
        where, params = self._row_filter(client, claim_token, bot_id, update_id)
        with self.lock:
            cur = self.db.execute(
                f"UPDATE updates SET claimed_at=? WHERE {where}",
                [self.now(), *params])
            self.db.commit()
        result = {"ok": bool(cur.rowcount), "touched": cur.rowcount}
        if not cur.rowcount:
            result["error"] = "claim_lost"
        return result

    def done(self, client, update_id, claim_token, bot_id,
             reply_message_id=None):
        where, params = self._row_filter(client, claim_token, bot_id, update_id)
        with self.lock:
            cur = self.db.execute(
                "UPDATE updates SET status='done', done_at=?,"
                " claim_token=NULL,"
                f" reply_message_id=?, error=NULL WHERE {where}",
                [self.now(), reply_message_id, *params])
            self.db.commit()
        result = {"ok": cur.rowcount == 1}
        if cur.rowcount != 1:
            result["error"] = "claim_lost_or_row_missing"
        return result

    def fail(self, client, update_id, claim_token, bot_id, error=""):
        where, params = self._row_filter(client, claim_token, bot_id, update_id)
        with self.lock:
            cur = self.db.execute(
                "UPDATE updates SET status=CASE WHEN attempts>=? THEN 'failed'"
                f" ELSE 'pending' END, claim_token=NULL, error=? WHERE {where}",
                [MAX_ATTEMPTS, error, *params])
            self.db.commit()
        result = {"ok": cur.rowcount == 1}
        if cur.rowcount != 1:
            result["error"] = "claim_lost_or_row_missing"
        return result

    def stats(self, client):
        with self.lock:
            rows = self.db.execute(
                "SELECT status, COUNT(*) AS n FROM updates WHERE client_id=?"
                " GROUP BY status", (client.client_id,)).fetchall()
        return {"ok": True, "stats": [dict(r) for r in rows]}

    def _cleanup_locked(self, days, client):
        """Delete old finished rows. client=None means global.
        Caller holds the lock; returns the count dict (no commit)."""
        now = self.now()
        cutoff = now - days * 86400
        if client is None:
            scope, scope_params = "", []
            bot_scope, bot_params = "", []
        else:
            scope, scope_params = " AND client_id=?", [client.client_id]
            bots = client.bot_ids
            marks = ",".join("?" * len(bots)) or "NULL"
            bot_scope = f" AND (from_bot IN ({marks}) OR to_bot IN ({marks}))"
            bot_params = [*bots, *bots]
        done_cur = self.db.execute(
            "DELETE FROM updates WHERE status='done' AND done_at < ?"
            + scope, [cutoff, *scope_params])
        failed_cur = self.db.execute(
            "DELETE FROM updates WHERE status='failed'"
            " AND COALESCE(claimed_at, received_at) < ?" + scope,
            [now - 30 * 86400, *scope_params])
        tasks_cur = self.db.execute(
            "DELETE FROM bot_tasks WHERE status IN ('done','failed')"
            " AND COALESCE(done_at, claimed_at, created_at) < ?"
            + bot_scope, [cutoff, *bot_params])
        # Orchestration claims are leases: once expired they arbitrate
        # nothing and only accumulate.
        claims_cur = self.db.execute(
            "DELETE FROM bot_claims WHERE claimed_at <= ?",
            (now - ORCHESTRATION_LEASE_SECS,))
        return {"ok": True,
                "deleted_done": done_cur.rowcount,
                "deleted_failed": failed_cur.rowcount,
                "deleted_bot_tasks": tasks_cur.rowcount,
                "deleted_bot_claims": claims_cur.rowcount}

    def cleanup(self, client, days):
        with self.lock:
            result = self._cleanup_locked(days, client)
            self.db.commit()
        return result

    def cleanup_all(self, days=7):
        """Global cleanup across every client (background thread)."""
        with self.lock:
            result = self._cleanup_locked(days, None)
            self.db.commit()
        return result

    # -- allowlist API ---------------------------------------------------------

    def allowlist_list(self, client, bot_id):
        with self.lock:
            rows = self.db.execute(
                "SELECT bot_id, user_id, role, note, added_at FROM allowlist"
                " WHERE bot_id=? ORDER BY role, user_id", (bot_id,)).fetchall()
        return {"ok": True, "bot_id": bot_id,
                "allowlist": [dict(r) for r in rows]}

    def allowlist_add(self, client, bot_id, user_id, role, note=""):
        with self.lock:
            self.db.execute(
                "INSERT INTO allowlist (bot_id, user_id, role, note, added_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(bot_id, user_id) DO UPDATE SET"
                " role=excluded.role, note=excluded.note",
                (bot_id, user_id, role, note, self.now()))
            self.db.commit()
        return {"ok": True, "bot_id": bot_id, "user_id": user_id, "role": role}

    def allowlist_remove(self, client, bot_id, user_id):
        with self.lock:
            cur = self.db.execute(
                "DELETE FROM allowlist WHERE bot_id=? AND user_id=?",
                (bot_id, user_id))
            self.db.commit()
        return {"ok": bool(cur.rowcount), "removed": cur.rowcount}
