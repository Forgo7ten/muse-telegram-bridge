# VPS gateway

A single Python gateway on your own VPS connects every Telegram bot
and serves every Muse. (Background: this replaced a hosted queue
whose free request quota could not sustain several Muses polling
every 5 seconds.)

## Why a VPS

A Muse hook polling `/peek` every 5 seconds is ~17k requests/day
**per Muse** (one call: `/peek` returns queue and task-bus counts
together). A small VPS has no request quota: one gateway serves every bot and every Muse, and each Muse
only needs a client token.

The trade: you now run (and must secure) a server that holds every
bot token and queues message plaintext. Read
[Security boundaries](#security-boundaries-and-trust-model) before
deploying.

## Architecture

```
Telegram bots ──getUpdates long-poll (1 thread/bot)──▶ VPS gateway
                                                          │ SQLite (WAL)
Muse hook ──GET /peek?client_id=… (counts only, 5s)──▶  │
agent wakes ──POST /api/claim (Bearer client token)──▶   queue
agent replies ──Telegram Bot API directly (tools/tg.py)─▶ Telegram
agent ──POST /api/done|fail──▶ gateway
```

- `src/muse_telegram_gateway/` — the gateway package (uv project,
  entry point `muse-telegram-gateway`): `config.py` (fail-closed
  config validation), `admission.py` (whitelist roles,
  directed-at-bot group rules, owner-only callbacks, bot-to-bot
  rules), `poller.py` (per-bot `getUpdates` long-pollers),
  `store.py` (SQLite queue, claim tokens + 10-minute leases,
  allowlist), `bus.py` (multi-bot task bus), `http_api.py`,
  `telegram.py`, and `gateway.py` (facade + `main()`).
  `vps/` holds only deployment pieces (config example, Caddyfile,
  systemd unit).
- One **client** = one Muse. A client owns one or more bots and
  authenticates with its own bearer token; the gateway stores only
  the token's sha256. Queues and allowlists are strictly isolated:
  a client can only claim/inspect its own bots'. The one deliberate
  exception is the task bus, which can dispatch across clients —
  see [the shared-gateway trust model](#shared-gateway-trust-model)
  and `bus_cross_client` below.
- `/peek` is public but counts-only, because the Muse hook runs
  without secrets. One call returns both queue counts and task-bus
  counts (plus an `epoch` value the hook uses to tell fresh gateway
  state from a stale cached decision); `?bot_id=…` narrows the
  counts to one bot of the client. It reveals queue depth per
  `client_id`, never content.
- Replies still go out through `tools/tg.py` with the bot token in
  Muse's Secure Vault. **The bot token therefore exists in two
  places**: the gateway config (needed for `getUpdates`) and each
  Muse's vault (needed to reply). Rotating a bot token means
  updating both.
Python is managed with [uv](https://docs.astral.sh/uv/):
`pyproject.toml` + `uv.lock` pin the environment. The runtime is
intentionally stdlib-only (long-polling + SQLite + small JSON APIs
need no third-party packages), so `uv sync --frozen` is fast and the
deployment has no dependency surface; add libraries via uv only when
one earns its place.

## Deploy the gateway (VPS)

Prerequisites: a VPS with a domain pointing at it (HTTPS is
required — Muse VMs egress through a proxy, so bare IPs and custom
ports are unreliable), Python ≥ 3.10, uv, and a reverse proxy for
TLS (Caddy example included).

```bash
# 1. User, directories, checkout
sudo useradd --system --home /var/lib/muse-telegram-gateway muse-bridge
sudo mkdir -p /opt/muse-telegram-bridge /etc/muse-telegram-gateway \
              /var/lib/muse-telegram-gateway
sudo chown muse-bridge:muse-bridge /var/lib/muse-telegram-gateway
# clone/copy this repo into /opt/muse-telegram-bridge
cd /opt/muse-telegram-bridge
uv sync --frozen            # creates .venv + muse-telegram-gateway entry point
# manual run: uv run muse-telegram-gateway --config /etc/muse-telegram-gateway/config.json

# 2. Generate a client token per Muse; keep the plaintext for the
#    Muse side, put only its sha256 in the gateway config.
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
printf %s 'PASTE_TOKEN_HERE' | sha256sum   # -> token_sha256

# 3. Config (contains bot tokens: root-owned, 600, outside the repo)
sudo cp vps/config.example.json /etc/muse-telegram-gateway/config.json
sudoedit /etc/muse-telegram-gateway/config.json   # fill bots/owners/hashes
sudo chown root:muse-bridge /etc/muse-telegram-gateway/config.json
sudo chmod 640 /etc/muse-telegram-gateway/config.json

# 4. Delete any existing webhook for each bot (getUpdates and
#    webhooks conflict with HTTP 409; the gateway never deletes
#    webhooks itself). From a machine with the bot token:
python3 tools/tg.py delete-webhook

# 5. systemd + reverse proxy
sudo cp vps/systemd/muse-telegram-gateway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse-telegram-gateway
# add vps/Caddyfile.example (your domain) to your Caddyfile, reload Caddy

# 6. Verify
curl https://bridge.example.com/health
curl 'https://bridge.example.com/peek?client_id=king-main'
journalctl -u muse-telegram-gateway -f   # pollers, 409 hints, errors
```

Config reference (`vps/config.example.json`): `listen` (default
`127.0.0.1:8787` — keep it loopback behind the proxy), `db_path`,
`bus_cross_client` (default `true`; set `false` to forbid task-bus
dispatch between different clients — see
[the trust model](#shared-gateway-trust-model)), `verify_bots`
(default `true`; at startup the gateway calls `getMe` for every
bot and **refuses to start** if the returned id/username does not
match the config — a swapped or mistyped token fails closed
instead of polling the wrong bot. A network error during `getMe`
only logs a warning, so a Telegram outage cannot brick restarts),
and `clients[]`, each with `client_id`, `token_sha256`, and `bots[]`
(`bot_id`, `username`, `bot_token`, `owner_ids` — at least one,
fail-closed — plus optional `allowed_ids`, `partner_bot_ids`,
`strict_commands`, `instant_ack`). Client and bot ids must be
unique across the whole config: one `getUpdates` consumer per bot.
Only this config format is accepted — unknown keys (including any
legacy fields) are rejected at startup, not ignored. The same
applies to the Muse-side `tools/config.json`.

Updating: `git pull`, `uv sync --frozen`, `systemctl restart
muse-telegram-gateway`. Queued messages and poll offsets survive in
SQLite; a restart replays nothing already queued (dedupe on
`(bot_id, update_id)`).

## Connect a Muse

1. Put this repo in the Muse workspace and write
   `tools/config.json` from `tools/config.example.json`:
   `gateway_base_url` (the HTTPS domain), `client_id`, `bot_id`,
   `bot_username`, `owner_ids`.
2. Give the Muse its client token: either the
   `TELEGRAM_BRIDGE_CLIENT_TOKEN` environment variable or
   `client_token_file` pointing at a chmod-600 file outside the repo.
3. Register the bot token in Muse's Secure Vault
   (`tools/tg.py` sends replies with it).
4. Install the hook (`hook/README.md`): copy
   `hook/telegram-queue.sh`, register at 5 s with
   `hook/hook-prompt.md` as the prompt, dry-run, enable. The script
   reads `gateway_base_url` + `client_id` from the config.
5. Verify: `python3 tools/doctor.py` (config, `/health`, `/peek`,
   authenticated stats, a `getMe` check that the bot token really
   belongs to the configured `bot_id`/`bot_username`, and the
   gateway's poller status via `/api/status`), then message the
   bot.

Several bots on one Muse: one client with several bots, one config
+ hook per bot (`TELEGRAM_BRIDGE_CONFIG` / `TELEGRAM_BRIDGE_NAME`),
each config naming its own `bot_id`. Several Muses: one client
each, distinct tokens — revoke a Muse by removing its client (or
rotating its `token_sha256`) and restarting the gateway.

## Security boundaries and trust model

- **The VPS is the trust center.** Its config holds every bot token
  and its database holds queued message plaintext. Compromise of
  the VPS = compromise of every bot and every queued conversation.
  Keep it patched, SSH key-only, firewall to 22/80/443, config
  640/root-owned, DB directory owned by the service user only.
- **Client tokens are scoped and revocable**, stored hashed
  (sha256, constant-time compare). A leaked client token exposes
  only that client's queue — rotate it in the gateway config and on
  that Muse.
- **Admission filtering happens before queueing** (whitelist roles
  owner/member/bot, private chats whitelist-only, groups
  directed-at-bot only, callbacks owner-only, empty whitelist fails
  closed), so stranger spam never wakes an agent. `/allow` changes
  take effect immediately.
- **`/peek` is public counts-only.** Anyone who knows a `client_id`
  can see that client's queue depth and oldest-message time. Treat
  client ids as unguessable-ish names if that matters; content and
  identities are never exposed.
- **Logs never contain payloads or tokens** (method + path only;
  Telegram errors are logged by status/description, never URL).
- **HTTP surface is bounded**: request bodies are capped
  (256 KiB — the Caddy example enforces the same at the edge) and
  idle/slow requests time out.
- **Retention runs itself**: a background cleanup periodically
  deletes old rows (`done` > 7 days, `failed` > 30 days by
  default, same for finished bus tasks); `queue.py cleanup` still
  works for an immediate manual pass. No cron job needed.
- **The DB file is created `600`** (service user only) with
  `synchronous=FULL`, so a power loss cannot acknowledge a queue
  write that never reached disk. Back it up as
  described under [Backups](#backups) — and protect the backup
  like the DB.

### Shared-gateway trust model

Joining someone else's gateway (or hosting other people's Muses on
yours) is a trust decision, not just a config change:

- **The gateway operator sees plaintext.** Every queued message
  and bus task sits readable in the operator's SQLite DB, and the
  operator's config holds every bot token. There is no
  end-to-end encryption to hide behind; only join a gateway whose
  operator you trust with your conversations and your bot.
- **Cross-client dispatch is the one isolation exception.** With
  `bus_cross_client: true` (the default), one client's bot can
  dispatch a bus task to another client's bot — that is what makes
  multi-Muse orchestration work. Each task records
  `origin_user_id` and `origin_role` (the human who ultimately
  asked, and their role *on the assigner's bot*), and the
  executing agent must treat the task at that origin level: an
  origin who is owner of the assigner is **not** thereby owner of
  the executor, and must never gain owner-private access on the
  executing side unless `origin_user_id` is also an owner there.
  A task with no trustworthy origin gets member-level treatment at
  most.
- **Isolation option**: set `bus_cross_client: false` to reject
  bus dispatch between different clients entirely (bots of the
  same client can still dispatch to each other). Use it when
  clients on one gateway should not be able to task each other at
  all — e.g. hosting a friend's Muse purely as a courtesy. Note
  it does not hide plaintext from the operator; it only closes
  the dispatch channel between clients.

## Operations

### `/api/status` and doctor checks

`GET /api/status` (authenticated with the client token, like the
other `/api/*` endpoints) reports the gateway's per-bot poller
state — which bots are polling, and each poller's recent error /
backoff state — so "messages stopped arriving" can be split into
*gateway not polling* vs *hook/agent not claiming* without SSH.
`tools/doctor.py` uses it, and additionally runs a `getMe` check
(the bot token in the Muse's vault must resolve to the configured
`bot_id`/`bot_username`), on top of its config, `/health`,
`/peek`, and authenticated-stats checks. A `getMe` mismatch after
a token rotation almost always means the gateway config and the
Muse vault were rotated out of sync — update both.

### Backups

The DB runs in WAL mode, so **never `cp` a live `gateway.db`**:
recently queued messages may exist only in the `gateway.db-wal`
sidecar, and copying the main file alone (or the files at
different moments) yields a torn, silently-stale backup. Use
SQLite's online backup instead, which produces one consistent
file while the gateway keeps running:

```bash
sqlite3 /var/lib/muse-telegram-gateway/gateway.db \
  ".backup '/var/backups/gateway-$(date +%F).db'"
# or, equivalently:  VACUUM INTO '/var/backups/gateway-….db';
chmod 600 /var/backups/gateway-*.db   # plaintext + queue state
```

The backup contains message plaintext and claim state: store and
encrypt it like the DB itself (the live DB file is `600`; keep
backups `600` too). Restoring is: stop the gateway, replace
`gateway.db` with the backup (delete any stale `-wal`/`-shm`
sidecars), start the gateway.

### Config changes and orphaned data

Restarting with an edited config reconciles the client↔bot
mapping automatically: a bot moved to a different client takes
its queued rows and allowlist with it, so the new owning client
can claim what was already queued. **Removing a bot (or a whole
client) does not delete its data**: pending rows for a bot that
no longer exists in the config are retained and logged as a
warning at startup, rather than silently dropped — queued
messages are never destroyed by a config typo. To deal with
orphans deliberately, either re-add the bot to the config (its
pending rows become claimable again) or, after a backup and with
the gateway stopped, delete them by hand:

```bash
sqlite3 /var/lib/muse-telegram-gateway/gateway.db \
  "DELETE FROM updates WHERE bot_id = <removed_bot_id>;"
# likewise check allowlist / bot_tasks / bot_state for that bot_id
```

### Telegram quirks worth knowing

- **Anonymous admins (`sender_chat`) are not supported.** A group
  message sent anonymously "as the chat" carries `sender_chat`
  instead of a user, so there is no numeric `user_id` to check
  against the whitelist or assign a role to — identity here is
  the numeric `user_id` only, and a chat id is not a person. Such
  messages are dropped at admission, even from the group's own
  admins; post under your personal identity to reach the bot.
- **Edited messages can re-trigger.** An `edited_message` update
  is admitted like a new message (so editing in an @mention works),
  which means editing a message the agent already answered can
  wake it again and produce a second reply. That is accepted
  behavior, not a dedupe bug — `(bot_id, update_id)` dedupe does
  not suppress edits, since each edit is a distinct update.
- **`update_id` resets after a quiet week.** Per Telegram's Bot
  API documentation, if a bot receives no updates for a week, the
  next `update_id` is chosen randomly instead of continuing the
  sequence. The gateway defends against this: it does not assume
  ids grow monotonically forever, so a post-idle id far below the
  stored offset is treated as a sequence reset (offset/dedupe
  baseline re-established) instead of being dropped as an
  already-seen duplicate or wedging the poll offset.

## Troubleshooting

- **409 Conflict in gateway logs**: a webhook is still set for that
  bot (or another poller is running). Run `tools/tg.py
  delete-webhook`, confirm with `tg.py get-webhook-info`, wait for
  the next retry (exponential backoff, max 60 s).
- **Hook never wakes**: `curl 'https://…/peek?client_id=…'` from
  outside; check the hook config's `gateway_base_url`/`client_id`,
  and that the domain is HTTPS on 443 (Muse's egress proxy rejects
  bare IPs/custom ports). `tools/doctor.py` checks the same path
  from inside the Muse.
- **`unauthorized` from queue/bus tools**: the client token doesn't
  match `token_sha256` in the gateway config (hash of the exact
  token string, no trailing newline — `printf %s`, not `echo`).
- **`bot_not_owned_by_client`**: the config's `bot_id` belongs to a
  different client in the gateway config.
- **Messages queue but agent doesn't claim**: check
  `queue.py stats`; stale `processing` rows are reclaimable after
  the 10-minute lease and re-wake the hook automatically.
- **Instant ack missing**: `instant_ack` is per-bot in the gateway
  config and best-effort; failures are logged and never block
  queueing.
