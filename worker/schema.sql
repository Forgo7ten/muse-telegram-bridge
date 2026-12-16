-- One D1 per Telegram bot. Deploy using a fresh development database.
CREATE TABLE IF NOT EXISTS allowlist (
  user_id  INTEGER PRIMARY KEY CHECK (user_id > 0),
  role     TEXT NOT NULL CHECK (role IN ('owner', 'member', 'bot')),
  note     TEXT NOT NULL DEFAULT '',
  added_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS updates (
  update_id        INTEGER PRIMARY KEY,
  chat_id          INTEGER,
  chat_type        TEXT,
  user_id          INTEGER NOT NULL,
  kind             TEXT NOT NULL CHECK (kind IN ('human', 'callback', 'partner_task')),
  sender_role      TEXT NOT NULL,
  payload          TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed')),
  received_at      INTEGER NOT NULL,
  claimed_at       INTEGER,
  claim_token      TEXT,
  attempts         INTEGER NOT NULL DEFAULT 0,
  reply_message_id INTEGER,
  error            TEXT,
  done_at          INTEGER,
  CHECK ((kind = 'human' AND sender_role IN ('owner', 'member'))
      OR (kind = 'callback' AND sender_role = 'owner')
      OR (kind = 'partner_task' AND sender_role = 'bot'))
);
CREATE INDEX IF NOT EXISTS idx_updates_status ON updates (status, update_id);
CREATE INDEX IF NOT EXISTS idx_updates_claim ON updates (claim_token);
CREATE INDEX IF NOT EXISTS idx_updates_chat_lease
  ON updates (chat_id, status, claimed_at, update_id)
  WHERE status IN ('pending', 'processing');
