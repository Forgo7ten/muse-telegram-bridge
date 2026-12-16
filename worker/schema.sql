-- D1 queue for Telegram updates. One row per Telegram update_id.
CREATE TABLE IF NOT EXISTS updates (
  update_id        INTEGER PRIMARY KEY,
  chat_id          INTEGER,
  chat_type        TEXT,
  user_id          INTEGER,
  payload          TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending',  -- pending|processing|done|failed
  received_at      INTEGER NOT NULL,
  claimed_at       INTEGER,
  claim_token      TEXT,
  attempts         INTEGER NOT NULL DEFAULT 0,
  ack_message_id   INTEGER,
  reply_message_id INTEGER,
  error            TEXT,
  done_at          INTEGER
);
CREATE INDEX IF NOT EXISTS idx_updates_status ON updates (status, update_id);
CREATE INDEX IF NOT EXISTS idx_updates_chat ON updates (chat_id, update_id);
CREATE INDEX IF NOT EXISTS idx_updates_claim ON updates (claim_token);

-- Whitelist: only these Telegram user ids may reach the agent.
-- role: 'owner' (full access) | 'member' (converse + read-only help) |
-- 'bot' (whitelisted partner bot: bot-to-bot dispatch/report only).
-- Seeded by deploy.py from --owner-ids/--allowed-ids; maintained at
-- runtime with `tools/queue.py allowlist` or the owner's /allow and
-- /deny bot commands. The Worker merges this table with the
-- OWNER_IDS / ALLOWED_IDS env vars (env wins on conflicts).
CREATE TABLE IF NOT EXISTS allowlist (
  user_id  INTEGER PRIMARY KEY,
  role     TEXT NOT NULL DEFAULT 'member',
  note     TEXT,
  added_at INTEGER NOT NULL
);

-- Multi-bot task bus: bot-to-bot dispatch and reporting. Lives in the
-- bridge D1 by default, or in a shared BUS_DB when several bridges
-- (possibly different Muses) coordinate. Telegram never delivers one
-- bot's messages to another bot, so dispatch/reporting ride this table
-- instead of group messages.
CREATE TABLE IF NOT EXISTS bot_tasks (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  from_bot      INTEGER NOT NULL,
  to_bot        INTEGER NOT NULL,
  chat_id       INTEGER,
  reply_to      INTEGER,
  task          TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending|processing|done|failed
  result        TEXT,
  created_at    INTEGER NOT NULL,
  claimed_at    INTEGER,
  claim_token   TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  done_at       INTEGER,
  reported_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bot_tasks_to ON bot_tasks (to_bot, status, id);
CREATE INDEX IF NOT EXISTS idx_bot_tasks_from ON bot_tasks (from_bot, status, id);

-- Orchestration arbitration: when several bots receive the same group
-- message, the first agent to claim (chat_id, message_id) becomes the
-- primary actor; the others stand down. Keeps the Worker a dumb
-- forwarder and lets agents decide semantically who should act.
CREATE TABLE IF NOT EXISTS bot_claims (
  chat_id    INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  bot_id     INTEGER NOT NULL,
  claimed_at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, message_id)
);
