# muse-telegram-bridge

[![CI](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![uv](https://img.shields.io/badge/uv-managed-de5fe9.svg)](https://docs.astral.sh/uv/)

Connect Telegram bots to [Muse](https://muse.ai) (Meta's personal
AI agent) through a Python gateway on your own VPS — one gateway
serves many bots and many Muses, with no request quota.

[中文说明](README.zh-CN.md)

```
Telegram bots ──getUpdates long-poll (1 thread/bot)──▶ VPS gateway
                                                          │ SQLite (WAL)
Muse hook ──GET /peek?client_id=… (counts only, 5s)──▶  │
agent wakes ──POST /api/claim (Bearer client token)──▶   queue
agent replies ──Telegram Bot API directly (tools/tg.py)─▶ Telegram
agent ──POST /api/done|fail──▶ gateway
```

## Why

A Muse agent runs in a VM that is replaced frequently, so a Telegram
listener inside it dies regularly. Muse's hook runner lives outside
the VM and can poll every 5 seconds — but that is ~17k requests/day
per Muse, which exhausts hosted free-tier
quotas once several Muses share an account. A small VPS has no such
quota: the gateway long-polls every bot, queues messages in SQLite,
and each Muse's hook pulls work in. VM replacements become
invisible — messages wait a few seconds in the queue.

## Features

- **Many bots, many Muses, one gateway** — each Muse is a *client*
  with its own bearer token (only its sha256 is stored) owning one
  or more bots; queues/allowlists are strictly isolated, and the
  task bus is the one deliberate cross-client channel (can be
  disabled with `bus_cross_client: false`).
- **Instant acknowledgment + streaming feel** — optional
  “收到，正在处理…” from the gateway within a second, then a typing
  indicator, tool-progress edits, and the final answer streamed by
  progressive edits.
- **Group-safe** — in groups the bot only answers @mentions, replies
  to its own messages, and commands addressed to it. Bot Privacy
  Mode stays on.
- **Whitelist + trust tiers** — only whitelisted user ids (gateway
  config seeds + runtime allowlist) reach the agent; everyone else
  is dropped at the gateway before queueing. The owner gets full
  agent access; whitelist members get conversation and read-only
  help, never owner-private information or state-changing actions.
  Owners maintain the whitelist from Telegram (`/allow`, `/deny`,
  `/list`) or `queue.py allowlist`. Identity is the numeric
  Telegram `user_id` only.
- **Multi-bot orchestration** — bots in one group arbitrate who
  acts (`bus.py claim-orchestration`), dispatch tasks to each other
  and report back through the gateway task bus, woken by the
  counts-only `/peek` (queue + bus counts in one call). Bus tasks
  carry `origin_user_id`/`origin_role`, so a dispatched task never
  gains more trust on the executing side than its origin had. See
  [docs/multi-bot-orchestration.md](docs/multi-bot-orchestration.md).
- **Duplicate-proof queue** — claim tokens with a 10-minute lease
  and heartbeat; two agent turns can never process the same message
  twice, and lost claims are detected instead of silently
  duplicated. Poll offsets persist; replays dedupe on
  `(bot_id, update_id)`.
- **Stdlib-only Python, uv-managed** — `pyproject.toml` + `uv.lock`
  pin the environment; the gateway is a src-layout package
  (`src/muse_telegram_gateway/`, entry point
  `muse-telegram-gateway`) with zero runtime dependencies.
- **Secret hygiene** — bot tokens live in the gateway config
  (root-owned, outside the repo) and each Muse's Secure Vault;
  client tokens are stored hashed. Never in chat or git.

## Architecture

| Component | Role |
|---|---|
| `src/muse_telegram_gateway/` | Gateway package: `config.py` fail-closed validation, `admission.py` whitelist/directed filtering, `poller.py` per-bot `getUpdates` threads, `store.py` SQLite queue + allowlist, `bus.py` task bus, `http_api.py`, `telegram.py`, `gateway.py` facade + `main()` |
| `vps/` | Deployment pieces only: `config.example.json`, `Caddyfile.example`, `systemd/` unit |
| `hook/telegram-queue.sh` | Muse hook: polls counts-only `/peek` (queue + bus counts, optional `bot_id` filter) every 5 s, wakes the agent on new work |
| `hook/hook-prompt.md` | Standing instructions for the woken agent turn |
| `tools/queue.py` / `tools/bus.py` | Agent-side gateway API clients (claim/touch/done/fail/allowlist; bus dispatch/report) |
| `tools/tg.py` | Telegram Bot API helper (send, edit, typing, media, webhook admin, bot profile/commands) |
| `tools/doctor.py` | Diagnosis: config, token, gateway health, `getMe` identity check, poller status via authenticated `/api/status` |

Details: [docs/architecture.md](docs/architecture.md),
[docs/how-it-works.md](docs/how-it-works.md) (中文原理),
[docs/multi-bridge.md](docs/multi-bridge.md).

## Requirements

- A **VPS** with a domain pointing at it (HTTPS on 443 is required —
  Muse VMs egress through a proxy, so bare IPs/custom ports are
  unreliable), Python ≥ 3.10, [uv](https://docs.astral.sh/uv/), and
  a reverse proxy for TLS (Caddy example included).
- **Muse** with this repository in the workspace.
- A **dedicated Telegram bot** per Muse/bot from
  [@BotFather](https://t.me/BotFather) (`/newbot`). Keep **Privacy
  Mode on** (default). Delete any existing webhook before starting
  (`tools/tg.py delete-webhook`) — webhooks and `getUpdates`
  conflict with HTTP 409.
- Your numeric Telegram user id, found before deploying — ask
  [@userinfobot](https://t.me/userinfobot). The gateway fails
  closed: a bot without an owner is rejected at startup.

## Installation

Full walkthrough: [docs/vps.md](docs/vps.md). In short:

```bash
# On the VPS: checkout, environment, config, service
cd /opt/muse-telegram-bridge
uv sync --frozen
sudo cp vps/config.example.json /etc/muse-telegram-gateway/config.json
sudoedit /etc/muse-telegram-gateway/config.json  # bots, owners, token hashes
sudo cp vps/systemd/muse-telegram-gateway.service /etc/systemd/system/
sudo systemctl enable --now muse-telegram-gateway
# point your domain at the gateway via vps/Caddyfile.example
curl https://bridge.example.com/health
```

Then connect each Muse (step-by-step agent checklist:
[docs/agent-setup.md](docs/agent-setup.md)): write `tools/config.json` from
`tools/config.example.json` (`gateway_base_url`, `client_id`,
`bot_id`, `bot_username`, `owner_ids`), provide the client token
(`TELEGRAM_BRIDGE_CLIENT_TOKEN` or `client_token_file`), register
the bot token in Muse's Secure Vault, install the hook
([hook/README.md](hook/README.md): 5 s poll, dry-run, enable), and
verify with `python3 tools/doctor.py`. Only the current config
format is accepted — unknown/legacy keys are rejected, not ignored.

## Usage

**Talking to the bot**

- Private chat (owner): full Muse access — ask anything, send
  photos/documents/voice (the agent downloads and inspects them).
- Groups: @mention the bot or reply to its messages. Everyone
  whitelisted can ask questions; only the owner can direct actions.
- Command menu: `/start`, `/help`, `/status`, `/whoami`, plus
  owner-only `/allow <user_id>`, `/deny <user_id>`, `/list`.
- Multi-bot groups: ask one bot to involve others; it dispatches
  via the task bus and reports back consolidated.

**Operating the bridge**

```bash
python3 tools/doctor.py                       # config/token/gateway checks
python3 tools/queue.py stats                  # queue counts (this client)
python3 tools/queue.py allowlist list --bot-id <id>
python3 tools/queue.py cleanup --days 7       # manual pass; gateway also cleans up periodically
python3 tools/tg.py get-webhook-info          # must show no webhook set
journalctl -u muse-telegram-gateway -f        # on the VPS: pollers, errors
```

- **Pause**: disable the hook in Muse; messages keep queueing in
  SQLite. **Resume**: enable it; the backlog drains in order.
- **Update**: `git pull`, `uv sync --frozen`,
  `systemctl restart muse-telegram-gateway`. Queued messages and
  poll offsets survive.

## Configuration

Gateway config (`/etc/muse-telegram-gateway/config.json`, see
`vps/config.example.json`): `listen` (default `127.0.0.1:8787`,
loopback behind the proxy), `db_path`, `bus_cross_client`
(default `true`; `false` forbids cross-client bus dispatch),
`verify_bots` (default `true`; startup `getMe` per bot, id/username
mismatch refuses to start, network errors only warn), and
`clients[]` — each with
`client_id`, `token_sha256`, and `bots[]` (`bot_id`, `username`,
`bot_token`, `owner_ids`, optional `allowed_ids`,
`partner_bot_ids`, `strict_commands`, `instant_ack`).

Muse-side config (`tools/config.json`, see
`tools/config.example.json`): `gateway_base_url`, `client_id`,
`bot_id`, `bot_username`, `owner_ids`, `allowed_ids`,
`partner_bot_ids`, `client_token_file`. The client token itself
comes from `TELEGRAM_BRIDGE_CLIENT_TOKEN` or that file (chmod 600,
outside the repo).

## Development

```bash
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen muse-telegram-gateway --help
bash -n hook/telegram-queue.sh
```

Runtime is stdlib-only by design; add dependencies via uv only
when one earns its place.

## Security

The VPS is the trust center: its config holds every bot token and
its database holds queued message plaintext — **whoever operates
the gateway can read every queued message and bus task**, so only
join a gateway whose operator you trust (and set
`bus_cross_client: false` if hosted clients must not task each
other). Keep it patched, SSH key-only, firewall to 22/80/443,
config root-owned, DB file `600`. Client tokens are scoped,
hashed, and revocable; admission filtering happens before
queueing (anonymous-admin `sender_chat` messages are dropped —
identity is the numeric `user_id` only; edited messages may
re-trigger a reply); `/peek` is public counts-only (treat
`client_id` as unguessable-ish); request bodies are
capped; logs never contain payloads or tokens. Back the DB up
with `sqlite3 .backup` / `VACUUM INTO`, never `cp` of the live
WAL database. Read
[docs/vps.md](docs/vps.md#security-boundaries-and-trust-model)
before deploying, especially before letting other people's Muses
join your gateway.

*Unofficial project — not affiliated with Meta.*

## License

MIT
