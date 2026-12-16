# Architecture

## Why a queue outside the VM

A Muse agent runs in a VM that is replaced frequently; any long-lived listener process inside it dies with the VM, and watchdog restarts are slow or unreliable. Muse's hook runner, however, lives outside the VM and can poll as often as every 5 seconds. So this project puts the *receiving* half on infrastructure that never sleeps (Cloudflare Worker + D1) and lets the hook *pull* work into the agent:

```
Telegram ──POST /tg-webhook──▶ Worker ──INSERT──▶ D1 `updates`
                                                    │
   Muse hook (5 s): GET /peek ──▶ {pending: n} ───┤
        │ n > 0 → wake agent                        │
        ▼                                           │
   agent: queue.py claim ──UPDATE…RETURNING─────────┘
        │  process each row (tg.py: typing → progress edits → answer)
        ▼
   queue.py done / fail ──UPDATE … WHERE claim_token=?
```

VM replacement during processing is harmless: the claim lease expires and the message is re-claimed by the next turn.

## Worker endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /tg-webhook` | `X-Telegram-Bot-Api-Secret-Token` header (constant-time compare) | Receive Telegram updates, enqueue |
| `GET /peek` | public, counts only | Hook polling target (hooks run without connector credentials) |
| `GET /health` | public | Liveness |

The Worker never returns message content over HTTP. Muse reads queue rows through the Cloudflare D1 API using the connector's OAuth credentials (`tools/queue.py`).

## Ingest filtering (Worker)

An update is enqueued only if the bot should answer it:

- **Private chats**: only from `OWNER_IDS`. Strangers are dropped silently (and never acked). Fail closed: if `OWNER_IDS` is empty or unparseable, every private chat and callback is dropped (`owner_not_configured`) — discover the owner's numeric id before deploying (`@userinfobot`, or `tg.py get-updates` before the webhook is set); `deploy.py` refuses to deploy without at least one valid positive id.
- **Groups/supergroups**: only when the message @mentions the bot, replies to a bot message, or is a command addressed to this bot (`/cmd@thisbot`, or a bare `/cmd` — with Privacy Mode on, Telegram only delivers those to the bot anyway). Commands for other bots (`/cmd@otherbot`) are ignored.
- Edited messages are treated like new ones, with `user_id` read from `edited_message.from`.
- Non-message updates (joins, pins, callbacks…) are ignored.

Enqueued rows keep the full update JSON in `payload`; `update_id` is the primary key, so Telegram's webhook retries deduplicate naturally (`INSERT OR IGNORE`).

### Instant ack

If the `BOT_TOKEN` secret is set on the Worker, it immediately posts “收到，正在处理…” and stores `ack_message_id`; the agent later edits that message into progress and the final answer. Ack failures never block enqueueing. Without the secret, the agent sends the ack itself a few seconds later.

## Queue semantics (D1)

States: `pending → processing → done | failed`. Claiming is a single atomic `UPDATE … WHERE update_id IN (SELECT … LIMIT ?)` that stamps a random `claim_token`, `claimed_at`, and increments `attempts`. Two concurrent agent turns therefore get disjoint batches.

- **Lease**: 10 minutes. `touch` renews `claimed_at` for long tasks.
- **Reclaim**: rows stuck in `processing` past the lease become claimable again (VM died mid-turn).
- **Ownership check**: `done`/`fail`/`touch` require the matching `claim_token` and verify `meta.changes`; a lost claim returns `claim_lost` instead of silently succeeding — this is what prevents duplicate replies after a lease takeover.
- **Retry cap**: `fail` returns the row to `pending` until `attempts >= 3`, then marks it `failed`.
- **Cleanup**: `done`/`failed` rows older than N days are deleted on demand.

D1 is SQLite, so the claim SQL is unit-tested against in-memory SQLite in `tests/test_helpers.py`.

## Muse side

- **Hook** (`hook/telegram-queue.sh`): polls `/peek` every 5 s with a 15 s wake cooldown, and always emits a `silent`/`wake` decision — even on network or JSON errors (fail-silent, never crash-loop).
- **Agent turn** (`hook/hook-prompt.md`): claim up to 5 rows, process oldest-first, heartbeat with `touch`, reply with `tools/tg.py` (typing indicator → progress edits → final answer, auto-split at 4096 chars, 429-aware), then `done`/`fail` per row.
- **Media**: photos/documents/voice arrive as `file_id`s in the payload; `tg.py get-file` downloads them into the workspace for the agent to inspect.

## Trust model

Identity is the numeric Telegram `user_id`, full stop.

| Sender | Treatment |
|---|---|
| Owner (`OWNER_IDS` / allowlist role `owner`) | Full agent access, same as talking to Muse directly. In groups, replies stay public-safe. Only the owner can run `/allow`, `/deny`, `/list`, and only owner button clicks count as choices |
| Whitelist member (`ALLOWED_IDS` / role `member`) | Trusted guest: conversation, Q&A, read-only research, drafting. No state-changing actions on the owner's behalf, no owner-private information; beyond-scope requests are flagged for owner approval |
| Anyone else | Dropped at the Worker before queueing (private and group alike). If a row ever slips through, the agent marks it done without replying |

The first owner is bootstrapped at deploy time: discover the numeric id first (@userinfobot, or send the bot `/start` and run `tg.py get-updates` before the webhook is set), then deploy with `--owner-ids`. After that the owner maintains the whitelist from Telegram (`/allow`, `/deny`, `/list`), from the shell (`queue.py allowlist`), or by editing the Worker env vars in the Cloudflare dashboard.

### Multiple bots in one group

Each bot only ever sees messages directed at it (`/cmd@thisbot`, @mentions, replies), and Telegram does not deliver one bot's messages to another bot — so bots cannot coordinate through group messages. Instead:

- **Dumb forwarding + agent arbitration**: the Worker forwards every directed copy and never decides who acts. Agents arbitrate semantically through an atomic bus claim (`bot_claims`): the first agent that judges itself the addressee and claims (chat_id, message_id) becomes primary; the others stand down and wait for dispatch.
- **Bot-to-bot transport + task bus ledger**: with Bot-to-Bot Communication Mode on (`tg.py set-bot-to-bot`), dispatch and reporting ride group messages (`/task@targetbot`, replies, `/report@primary`) so the user sees the whole flow; the `bot_tasks` table (shared `BUS_DB`) records state and results, and counts-only `GET /bus-peek` wakes bots even if a group message is missed. Bot senders go through the same allowlist as humans, with role `bot` (seeded by `PARTNER_BOT_IDS` at deploy, or added in chat with `/allow @botusername` / replying to the bot's message); non-whitelisted bots are dropped like any stranger. See `docs/multi-bot-orchestration.md`.
- Use `STRICT_COMMANDS=1` so a bare `/cmd` does not make every bot answer at once.

Usernames and display names are attacker-controlled and are never used for authorization.

## Secrets inventory

| Secret | Where it lives | Who uses it |
|---|---|---|
| Bot token | Muse Secure Vault (`custom.telegram-bot`); optionally Cloudflare secret `BOT_TOKEN` | `tg.py` (via vault swap-in); Worker ack (if set) |
| Webhook secret | Worker `WEBHOOK_SECRET` binding + local `webhook-secret.txt` (600, git-ignored) | Telegram → Worker header check |
| Cloudflare OAuth | Muse connector | `deploy.py`, `queue.py` |

Nothing secret is committed to git; `tools/config.json` (ids and URLs only) is git-ignored too.
