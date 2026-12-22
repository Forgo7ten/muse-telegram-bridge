# Architecture

## Why a queue outside the VM

A Muse agent runs in a VM that is replaced frequently; any long-lived
listener process inside it dies with the VM. Muse's hook runner,
however, lives outside the VM and can poll as often as every 5
seconds. So the *receiving* half lives on a VPS that never sleeps,
and the hook *pulls* work into the agent:

```
Telegram bots ──getUpdates long-poll (1 thread/bot)──▶ VPS gateway
                                                          │ SQLite (WAL)
Muse hook (5 s): GET /peek?client_id=… ──▶ {pending: n} ─┤
        │ n > 0 → wake agent                             │
        ▼                                                 │
   agent: queue.py claim ──POST /api/claim (Bearer)───────┘
        │  process each row (tg.py: typing → progress edits → answer)
        ▼
   queue.py done / fail ──POST /api/done|fail (claim_token checked)
```

VM replacement during processing is harmless: the claim lease
expires and the message is re-claimed by the next turn. Deployment
and operations live in [vps.md](vps.md); this page is the design.

## Components

| Component | Role |
|---|---|
| `src/muse_telegram_gateway/` | The gateway package (uv project, entry point `muse-telegram-gateway`, stdlib-only). `config.py` fail-closed config validation; `admission.py` whitelist/directed-at-bot filtering; `poller.py` per-bot `getUpdates` long-pollers; `store.py` SQLite queue + allowlist; `bus.py` multi-bot task bus; `http_api.py` HTTP API; `telegram.py` Bot API transport; `gateway.py` facade + `main()` |
| SQLite (WAL) | Durable queue: `updates` (`pending → processing → done/failed`, claim tokens, leases, retries), `allowlist`, `bot_tasks`, `bot_claims`, `bot_state` (poll offsets) |
| `hook/telegram-queue.sh` | Muse hook: polls counts-only `/peek` every 5 s (queue + bus counts + `epoch` in one call, optional `bot_id` filter), wakes the agent on new work (15 s cooldown, always emits a silent/wake decision) |
| `hook/hook-prompt.md` | Standing instructions for the woken agent turn (claim → reply → done, trust tiers) |
| `tools/queue.py` / `tools/bus.py` | Agent-side clients for the gateway API (claim/touch/done/fail/stats/allowlist; bus dispatch/report) |
| `tools/tg.py` | Telegram Bot API helper (send, edit, typing, media download, webhook admin, bot profile/commands) |
| `tools/doctor.py` | Diagnosis: config, client token, gateway `/health` + `/peek`, authenticated stats, `getMe` identity check, poller status via `/api/status` |

## Ingest filtering (gateway)

Each bot has exactly one `getUpdates` consumer: its poller thread in
the gateway. An update is enqueued only if the bot should answer it:

- **Private chats**: only whitelisted senders (owner/member/bot
  roles). Strangers are dropped silently. Fail closed: a bot with
  no configured owner is rejected at config load.
- **Groups/supergroups**: only when the message @mentions the bot,
  replies to a bot message, or is a command addressed to this bot
  (`/cmd@thisbot`, or a bare `/cmd` unless `strict_commands` is on).
  Commands for other bots (`/cmd@otherbot`) are ignored. Privacy
  Mode stays on.
- **Callbacks**: owner only. **Bot-to-bot**: only whitelisted
  partner bots, only when directed at this bot (or private).
- Edited messages are treated like new ones — so editing an
  already-answered message can re-trigger a second reply.
  Anonymous-admin messages (`sender_chat`, no user) are dropped:
  there is no numeric `user_id` to whitelist. Non-message updates
  are ignored.

Enqueued rows keep the full update JSON in `payload`;
`UNIQUE(bot_id, update_id)` deduplicates replays. The poll offset
advances only after a whole batch is processed, so a crash mid-batch
replays it and dedupe absorbs the replay. Telegram may restart
`update_id` from a random value after a bot receives no updates
for a week, so the gateway detects that sequence reset instead of
dropping fresh messages as duplicates (see
[vps.md](vps.md#telegram-quirks-worth-knowing)).

### Instant ack

With `instant_ack` on for a bot, the gateway immediately posts
“收到，正在处理…” and stores `ack_message_id`; the agent later
edits that message into progress and the final answer. Ack failures
never block enqueueing; duplicate updates never double-ack.

## Queue semantics

States: `pending → processing → done | failed`. Claiming atomically
stamps a random `claim_token`, `claimed_at`, and increments
`attempts`; two concurrent agent turns get disjoint batches. Rows
are ordered by a gateway-wide `seq`, so one client with several
bots claims in arrival order.

- **Lease**: 10 minutes. `touch` renews it for long tasks.
- **Reclaim**: rows stuck in `processing` past the lease become
  claimable again (VM died mid-turn).
- **Ownership check**: `done`/`fail`/`touch` require the matching
  `claim_token` and the owning client; a lost claim returns
  `claim_lost` instead of silently succeeding.
- **Retry cap**: `fail` returns the row to `pending` until
  `attempts >= 3`, then marks it `failed`.
- **Cleanup**: a background pass periodically deletes `done`
  rows older than 7 days and `failed` rows older than 30 days
  (finished bus tasks likewise); `queue.py cleanup` triggers the
  same pass manually. The DB file is `600` with
  `synchronous=FULL`; back it up with `sqlite3 .backup` /
  `VACUUM INTO`, never `cp` of the live WAL database.

## Clients and isolation

One **client** = one Muse, owning one or more bots, authenticating
with its own bearer token (only its sha256 is stored). A client can
only claim, inspect, and maintain the allowlist of its own bots;
cross-client queue access is rejected. The task bus is the one
deliberate exception (below), and `bus_cross_client: false`
closes even that. `/peek` is public but counts-only — the hook
runs without secrets — and reveals queue + bus depth per
`client_id` (optionally filtered by `bot_id`), never content.
Config edits reconcile the client↔bot mapping on restart; a bot
removed from the config keeps its pending rows (retained +
warned, never silently deleted) until an operator re-adds it or
clears them by hand.

Replies go out through `tools/tg.py` with the bot token in Muse's
Secure Vault, so each bot token exists in two places (gateway
config for `getUpdates`, Muse vault for replies); rotate both.

## Trust model

Identity is the numeric Telegram `user_id`, full stop. Usernames
and display names are attacker-controlled and never used for
authorization.

| Sender | Treatment |
|---|---|
| Owner | Full agent access, same as talking to Muse directly. In groups, replies stay public-safe. Only the owner can run `/allow`, `/deny`, `/list`, and only owner button clicks count as choices |
| Whitelist member | Trusted guest: conversation, Q&A, read-only research, drafting. No state-changing actions on the owner's behalf, no owner-private information |
| Whitelisted partner bot | Bot-to-bot dispatch/report only |
| Anyone else | Dropped at the gateway before queueing (private and group alike) |

Owners are seeded in the gateway config (`owner_ids`, at least one
per bot); the runtime allowlist is maintained from Telegram
(`/allow`, `/deny`, `/list`) or `queue.py allowlist`, takes effect
immediately, and config seeds win over table rows. The VPS itself
is the trust center — see [vps.md](vps.md#security-boundaries-and-trust-model).

## Multiple bots in one group

Each bot only ever sees messages directed at it, and Telegram does
not deliver one bot's messages to another bot — so bots coordinate
through the gateway's task bus, not group messages:

- **Dumb forwarding + agent arbitration**: the gateway forwards
  every directed copy and never decides who acts. Agents arbitrate
  semantically through an atomic bus claim (`bot_claims`): the
  first agent that judges itself the addressee and claims
  (chat_id, message_id) becomes primary; the others stand down.
  One gateway DB serves every bot, so arbitration always spans
  Muses (`shared: true`).
- **Dispatch/report**: `bus.py create/claim/complete/fail` rides
  the `bot_tasks` table; the bus counts merged into `/peek` wake
  the target bot's hook and, when done, the assigner's hook to
  report. Each task records `origin_user_id`/`origin_role` — the
  human who ultimately asked and their role on the assigner's
  bot — and the executor treats it at that level, never elevated
  to its own owner by virtue of dispatch. Cross-client dispatch
  can be disabled with `bus_cross_client: false`.
  See [multi-bot-orchestration.md](multi-bot-orchestration.md).
