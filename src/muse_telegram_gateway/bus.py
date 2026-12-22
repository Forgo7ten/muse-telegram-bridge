"""Multi-bot task bus storage (bot_tasks / bot_claims).

One gateway DB serves every bot, so orchestration claims always
arbitrate across Muses (shared=True); there is no per-bridge bus.
Mixin composed into Gateway; relies on self.db / self.lock / self.now.
"""
import secrets

from .store import MAX_ATTEMPTS, ORCHESTRATION_LEASE_SECS, STALE_SECS

_TASK_COLUMNS = ("id, from_bot, to_bot, chat_id, reply_to, task,"
                 " attempts, created_at, origin_user_id, origin_role")


class BusMixin:
    # -- counts-only bus peek (public; hook holds no secrets) ------------

    def bus_peek(self, client, bot_id=None):
        """Bus counts for the client, or for one of its bots only."""
        bots = [bot_id] if bot_id is not None else client.bot_ids
        marks = ",".join("?" * len(bots))
        with self.lock:
            stale_cutoff = self.now() - STALE_SECS
            inbox = self.db.execute(
                "SELECT"
                " SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END)"
                "   AS pending_tasks,"
                " SUM(CASE WHEN status='processing' AND claimed_at < ?"
                "   THEN 1 ELSE 0 END) AS stale_tasks,"
                " MAX(CASE WHEN status='pending' THEN id END) AS max_task_id"
                f" FROM bot_tasks WHERE to_bot IN ({marks})"
                " AND status IN ('pending','processing')",
                (stale_cutoff, *bots)).fetchone()
            reports = self.db.execute(
                "SELECT COUNT(*) AS done_unreported,"
                " MAX(id) AS max_report_id,"
                " MAX(done_at) AS max_report_at"
                f" FROM bot_tasks WHERE from_bot IN ({marks})"
                " AND status IN ('done','failed') AND reported_at IS NULL",
                tuple(bots)).fetchone()
        return {"ok": True,
                "pending_tasks": inbox["pending_tasks"] or 0,
                "stale_tasks": inbox["stale_tasks"] or 0,
                "done_unreported": reports["done_unreported"] or 0,
                "max_task_id": inbox["max_task_id"] or 0,
                "max_report_id": reports["max_report_id"] or 0,
                "max_report_at": reports["max_report_at"] or 0,
                "epoch": self.epoch}

    # -- task bus API ------------------------------------------------------

    def bus_create(self, client, from_bot, to_bot, chat_id, reply_to, task,
                   origin_user_id=None, origin_role=None):
        if from_bot == to_bot:
            return {"ok": False, "error": "from_bot_equals_to_bot"}
        if not self.config.bus_cross_client:
            target = self.config.bot(to_bot)
            if target is None or target.client_id != client.client_id:
                return {"ok": False, "error": "cross_client_bus_disabled"}
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO bot_tasks (from_bot, to_bot, chat_id, reply_to,"
                " task, status, created_at, origin_user_id, origin_role)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (from_bot, to_bot, chat_id, reply_to, task, self.now(),
                 origin_user_id, origin_role))
            self.db.commit()
            task_id = cur.lastrowid
        return {"ok": True, "task_id": task_id, "to_bot": to_bot}

    def _fail_exhausted_tasks(self, bot_id, task_id=None, now=None):
        """Pending / lease-expired tasks that already burned
        MAX_ATTEMPTS attempts turn 'failed', never delivered again.
        Caller holds the lock."""
        now = self.now() if now is None else now
        sql = ("UPDATE bot_tasks SET status='failed', claim_token=NULL,"
               " done_at=COALESCE(done_at, ?)"
               " WHERE attempts>=? AND to_bot=?"
               " AND (status='pending'"
               "      OR (status='processing' AND claimed_at < ?))")
        params = [now, MAX_ATTEMPTS, bot_id, now - STALE_SECS]
        if task_id is not None:
            sql += " AND id=?"
            params.append(task_id)
        self.db.execute(sql, params)

    def bus_claim(self, client, bot_id, limit):
        token = secrets.token_hex(16)
        with self.lock:
            now = self.now()
            self._fail_exhausted_tasks(bot_id, now=now)
            self.db.execute(
                "UPDATE bot_tasks SET status='processing', claimed_at=?,"
                " claim_token=?, attempts=attempts+1"
                " WHERE id IN (SELECT id FROM bot_tasks WHERE to_bot=?"
                "   AND (status='pending'"
                "        OR (status='processing' AND claimed_at < ?))"
                "   ORDER BY id LIMIT ?)",
                (now, token, bot_id, now - STALE_SECS, limit))
            rows = self.db.execute(
                f"SELECT {_TASK_COLUMNS} FROM bot_tasks"
                " WHERE claim_token=? ORDER BY id", (token,)).fetchall()
            self.db.commit()
        return {"ok": True, "claim_token": token,
                "tasks": [dict(r) for r in rows]}

    def _bus_finish(self, client, task_id, claim_token, status, value):
        bots = client.bot_ids
        marks = ",".join("?" * len(bots))
        with self.lock:
            now = self.now()
            if status == "done":
                cur = self.db.execute(
                    "UPDATE bot_tasks SET status='done', result=?, done_at=?,"
                    " claim_token=NULL"
                    f" WHERE id=? AND claim_token=? AND status='processing'"
                    f" AND to_bot IN ({marks})",
                    (value, now, task_id, claim_token, *bots))
            else:
                cur = self.db.execute(
                    "UPDATE bot_tasks SET status=CASE WHEN attempts>=?"
                    " THEN 'failed' ELSE 'pending' END,"
                    " done_at=CASE WHEN attempts>=? THEN ? ELSE done_at END,"
                    " result=?, claim_token=NULL"
                    f" WHERE id=? AND claim_token=?"
                    f" AND status='processing' AND to_bot IN ({marks})",
                    (MAX_ATTEMPTS, MAX_ATTEMPTS, now, value, task_id,
                     claim_token, *bots))
            self.db.commit()
        result = {"ok": cur.rowcount == 1}
        if cur.rowcount != 1:
            result["error"] = "claim_lost_or_task_missing"
        return result

    def bus_touch(self, client, task_id, claim_token):
        bots = client.bot_ids
        marks = ",".join("?" * len(bots))
        with self.lock:
            cur = self.db.execute(
                "UPDATE bot_tasks SET claimed_at=? WHERE id=?"
                " AND claim_token=? AND status='processing'"
                f" AND to_bot IN ({marks})",
                (self.now(), task_id, claim_token, *bots))
            self.db.commit()
        result = {"ok": cur.rowcount == 1}
        if cur.rowcount != 1:
            result["error"] = "claim_lost_or_task_missing"
        return result

    def bus_complete(self, client, task_id, claim_token, result):
        return self._bus_finish(client, task_id, claim_token, "done", result)

    def bus_fail(self, client, task_id, claim_token, error=""):
        return self._bus_finish(client, task_id, claim_token, "failed", error)

    def bus_list(self, client, bot_id, as_who="both", limit=50,
                 unreported_only=False):
        if as_who == "assigner":
            where, params = "from_bot=?", [bot_id]
        elif as_who == "worker":
            where, params = "to_bot=?", [bot_id]
        else:
            where, params = "(from_bot=? OR to_bot=?)", [bot_id, bot_id]
        if unreported_only:
            where += " AND reported_at IS NULL"
        with self.lock:
            rows = self.db.execute(
                "SELECT id, from_bot, to_bot, chat_id, reply_to, task,"
                " status, result, attempts, created_at, claimed_at,"
                " done_at, reported_at, origin_user_id, origin_role"
                f" FROM bot_tasks WHERE {where} ORDER BY id DESC LIMIT ?",
                [*params, limit]).fetchall()
        return {"ok": True, "tasks": [dict(r) for r in rows]}

    def bus_ack_report(self, client, task_id):
        """Idempotent: acknowledging an already-reported task succeeds
        again and keeps the first reported_at. Covers both 'done' and
        terminal 'failed' outcomes so failed dispatches can be reported
        once and cleared."""
        bots = client.bot_ids
        marks = ",".join("?" * len(bots))
        with self.lock:
            row = self.db.execute(
                "SELECT status, reported_at FROM bot_tasks WHERE id=?"
                f" AND from_bot IN ({marks})",
                (task_id, *bots)).fetchone()
            if row is None or row["status"] not in ("done", "failed"):
                return {"ok": False, "error": "task_not_found_or_not_owned"}
            if row["reported_at"] is None:
                self.db.execute(
                    "UPDATE bot_tasks SET reported_at=? WHERE id=?"
                    " AND reported_at IS NULL",
                    (self.now(), task_id))
                self.db.commit()
        return {"ok": True}

    def bus_stats(self, client, bot_id):
        with self.lock:
            inbox = self.db.execute(
                "SELECT"
                " SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END)"
                "   AS pending_tasks,"
                " SUM(CASE WHEN status='processing' THEN 1 ELSE 0 END)"
                "   AS processing_tasks"
                " FROM bot_tasks WHERE to_bot=?"
                " AND status IN ('pending','processing')",
                (bot_id,)).fetchone()
            outbox = self.db.execute(
                "SELECT"
                " SUM(CASE WHEN status IN ('done','failed')"
                "   AND reported_at IS NULL THEN 1 ELSE 0 END)"
                "   AS done_unreported,"
                " SUM(CASE WHEN status IN ('pending','processing')"
                "   THEN 1 ELSE 0 END) AS outstanding"
                " FROM bot_tasks WHERE from_bot=?"
                " AND status IN ('pending','processing','done','failed')",
                (bot_id,)).fetchone()
        return {"ok": True,
                "pending_tasks": inbox["pending_tasks"] or 0,
                "processing_tasks": inbox["processing_tasks"] or 0,
                "done_unreported": outbox["done_unreported"] or 0,
                "outstanding": outbox["outstanding"] or 0}

    def bus_peers(self, client):
        """Bots reachable on the task bus by this client (respects
        bus_cross_client), so agents can resolve @username <-> bot_id."""
        visible = self.config.bots if self.config.bus_cross_client \
            else client.bots
        return {"ok": True,
                "bots": [{"bot_id": b.bot_id, "username": b.username}
                         for b in visible]}

    def bus_claim_orchestration(self, client, chat_id, message_id, bot_id):
        """First claimant is primary for ORCHESTRATION_LEASE_SECS.
        Re-claiming as the holder is idempotent (and renews the
        lease); once the lease expires another bot may take over."""
        now = self.now()
        with self.lock:
            row = self.db.execute(
                "SELECT bot_id, claimed_at FROM bot_claims"
                " WHERE chat_id=? AND message_id=?",
                (chat_id, message_id)).fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO bot_claims"
                    " (chat_id, message_id, bot_id, claimed_at)"
                    " VALUES (?, ?, ?, ?)",
                    (chat_id, message_id, bot_id, now))
                self.db.commit()
                return {"ok": True, "primary": True,
                        "holder_bot_id": bot_id, "shared": True}
            if row["bot_id"] == bot_id:
                self.db.execute(
                    "UPDATE bot_claims SET claimed_at=?"
                    " WHERE chat_id=? AND message_id=?",
                    (now, chat_id, message_id))
                self.db.commit()
                return {"ok": True, "primary": True,
                        "holder_bot_id": bot_id, "shared": True}
            if row["claimed_at"] <= now - ORCHESTRATION_LEASE_SECS:
                self.db.execute(
                    "UPDATE bot_claims SET bot_id=?, claimed_at=?"
                    " WHERE chat_id=? AND message_id=? AND claimed_at<=?",
                    (bot_id, now, chat_id, message_id,
                     now - ORCHESTRATION_LEASE_SECS))
                self.db.commit()
                return {"ok": True, "primary": True,
                        "holder_bot_id": bot_id, "shared": True}
            holder = row["bot_id"]
        return {"ok": True, "primary": False,
                "holder_bot_id": holder, "shared": True}

    def bus_claim_task(self, client, task_id, bot_id):
        token = secrets.token_hex(16)
        with self.lock:
            now = self.now()
            self._fail_exhausted_tasks(bot_id, task_id, now=now)
            cur = self.db.execute(
                "UPDATE bot_tasks SET status='processing', claimed_at=?,"
                " claim_token=?, attempts=attempts+1"
                " WHERE id=? AND to_bot=? AND (status='pending'"
                "   OR (status='processing' AND claimed_at < ?))",
                (now, token, task_id, bot_id, now - STALE_SECS))
            if cur.rowcount != 1:
                self.db.commit()
                return {"ok": False, "error": "task_not_claimable"}
            row = self.db.execute(
                f"SELECT {_TASK_COLUMNS} FROM bot_tasks WHERE id=?",
                (task_id,)).fetchone()
            self.db.commit()
        return {"ok": True, "claim_token": token, "task": dict(row)}
