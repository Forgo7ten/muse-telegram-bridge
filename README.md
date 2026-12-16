# muse-telegram-bridge

[![CI](https://github.com/Walker/muse-telegram-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Walker/muse-telegram-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare-Workers%20%2B%20D1-orange.svg)](https://workers.cloudflare.com/)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)

Connect a Telegram Bot to [Muse](https://muse.ai) (Meta's personal AI agent) through a Cloudflare Worker + D1 message queue — **no server of your own to run or maintain**.

[中文说明](README.zh-CN.md)

```
Telegram ──webhook──▶ Cloudflare Worker ──▶ D1 queue
                                                ▲
              Muse hook polls /peek every 5s ──┘
              agent wakes → claims rows → replies via Telegram API → marks done
```

## Table of Contents

- [Introduction](#introduction)
- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Installation](#installation)
  - [Route A: Your own API token + scripts (recommended)](#route-a-your-own-api-token--scripts-recommended)
  - [Route B: Muse Cloudflare connector (OAuth)](#route-b-muse-cloudflare-connector-oauth)
  - [Route C: Manual dashboard setup](#route-c-manual-dashboard-setup)
  - [Common steps: hook, webhook, verification](#common-steps-hook-webhook-verification)
- [Usage](#usage)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Security](#security)
- [License](#license)

## Introduction

Muse's agent runs in a VM that is replaced frequently, so a Telegram listener process inside it dies regularly — watchdog restarts are slow and messages get lost. Muse's hook runner, however, lives outside the VM and can poll as often as every 5 seconds.

This project exploits that split: a Cloudflare Worker receives Telegram webhooks and stores them in a D1 queue that never sleeps; the Muse hook polls the queue and wakes the agent, which claims messages, replies through the Telegram Bot API (typing indicator → progress edits → streamed final answer), and marks them done. VM replacements become invisible — messages simply wait a few seconds in the queue.

## Features

- **No server to maintain** — Cloudflare Worker + D1 only; the free tier is plenty (hook polling ≈ 17k requests/day vs. a 100k/day quota).
- **Self-managed friendly** — deploy with your own scoped Cloudflare API token via one script (`tools/deploy.py`), diagnose with `tools/doctor.py`; or use Muse's OAuth connector, or configure everything manually in the dashboard.
- **Instant acknowledgment + streaming feel** — “收到，正在处理…” within a second, then a typing indicator, tool-progress edits, and the final answer streamed by progressive edits.
- **Group-safe** — in groups the bot only answers @mentions, replies to its own messages, and commands addressed to it. Bot Privacy Mode stays on.
- **Whitelist + trust tiers** — only whitelisted user ids (D1 `allowlist`, seeded by `OWNER_IDS`/`ALLOWED_IDS`) reach the agent; everyone else is dropped at the Worker before queueing. The owner gets full agent access; whitelist members get conversation and read-only help, never owner-private information or state-changing actions. Owners maintain the whitelist from Telegram (`/allow`, `/deny`, `/list`) or `queue.py allowlist`. Identity is the numeric Telegram `user_id` only.
- **Duplicate-proof queue** — claim tokens with a 10-minute lease and heartbeat; two agent turns can never process the same message twice, and lost claims are detected instead of silently duplicated.
- **Secret hygiene** — tokens live in environment variables on your machine or in Muse's Secure Vault. Never in chat, config files, or git.

## Architecture

| Component | Role |
|---|---|
| `worker/worker.js` | Cloudflare Worker: verifies the webhook secret, filters updates (owner private chats; directed group messages), writes rows to D1, optionally sends the instant ack, serves counts-only `GET /peek` |
| D1 `updates` table | Durable queue: `pending → processing → done/failed`, claim tokens, leases, retries |
| `hook/telegram-queue.sh` | Muse hook: polls `/peek` every 5 s, wakes the agent on new work (15 s cooldown, always emits a silent/wake decision) |
| `hook/hook-prompt.md` | Standing instructions for the woken agent turn (claim → reply → done, trust tiers) |
| `tools/deploy.py` | Idempotent deployment: D1 + schema, Worker upload, workers.dev route, config, verification; optional `--set-webhook` |
| `tools/doctor.py` | Diagnosis: token validity, permissions, config, Worker health, queue stats (`--write-test` proves write access) |
| `tools/queue.py` | Agent-side queue client (claim / touch / done / fail / stats / cleanup) |
| `tools/tg.py` | Telegram Bot API helper (send, edit, typing, media download, webhook admin, bot profile/commands) |
| `tools/cf_api.py` | Cloudflare API access layer: Muse connector mode, or direct mode with your API token |

Details: [docs/architecture.md](docs/architecture.md); message-flow walkthrough: [docs/how-it-works.md](docs/how-it-works.md).

## Requirements

- **Muse** with this repository in the workspace (`~/workspace/muse-telegram-bridge`).
- **A free Cloudflare account** — no card, no custom domain. Enable two-factor authentication (the D1 queue stores message text). The account needs a `workers.dev` subdomain (one dashboard click if missing).
- **A dedicated Telegram bot** from [@BotFather](https://t.me/BotFather) (`/newbot`). Use a fresh bot: webhook delivery and `getUpdates` polling conflict (HTTP 409). Keep **Privacy Mode on** (default).
- **Your numeric Telegram user id, found before deploying** — ask [@userinfobot](https://t.me/userinfobot), or send your new bot `/start` and run `python3 tools/tg.py get-updates` (works only before the webhook is set), then confirm which numeric id is yours. The Worker fails closed: without a valid `OWNER_IDS` it drops every private chat, so the id cannot be bootstrapped from the queue after deployment.
- For script runs on your own machine: **Python 3.10+** (standard library only, nothing to install).

## Installation

All routes end at the same place: a deployed Worker + D1 queue, a Muse hook, and a Telegram webhook. Pick one route for the Cloudflare side, then do the [common steps](#common-steps-hook-webhook-verification).

### Route A: Your own API token + scripts (recommended)

You control the credential and its scope; everything runs from scripts.

1. **Create a scoped API token.** Cloudflare dashboard → My Profile → API Tokens → Create Token. Start from the **“Edit Cloudflare Workers”** template and add **Account → D1 → Edit**. Set Account Resources to your account. (Required permissions: Workers Scripts: Edit, D1: Edit, Account Settings: Read.) A TTL such as 90 days is a good idea; don't add IP filtering if Muse will use the token (its egress IP varies). Step-by-step with screenshots-in-words: [docs/cloudflare-key-setup.md](docs/cloudflare-key-setup.md).
2. **Provide the token.** On your own machine: `cp .env.example .env` and fill in `CF_API_TOKEN` and `CF_ACCOUNT_ID` (`.env` is git-ignored), or export them in your shell. Inside Muse: store the token via the Secure Vault card Muse shows you (a `custom.cloudflare` credential) and set `CF_VIA_VAULT=1` — requests then carry a placeholder that Muse's proxy swaps for the vault secret. **Never paste the token into chat.**
3. **Check the setup:**

   ```bash
   python3 tools/doctor.py            # token, permissions, config, Worker health
   python3 tools/doctor.py --write-test   # optional: prove D1 write access
   ```

4. **Deploy:**

   ```bash
   python3 tools/deploy.py --bot-username <username> --bot-id <id> --owner-ids <your_user_id>
   ```

   The script runs a permission preflight first (fail-fast with fix hints), then creates/reuses the D1 database, applies the schema, uploads the Worker with its bindings, enables the workers.dev route, writes `tools/config.json`, and verifies `/health` + `/peek`. It is idempotent — re-run it any time. On your own machine you can add `--set-webhook` (with `BOT_TOKEN` in your environment) to also point Telegram at the Worker in the same run.

   > Wrangler users: `wrangler.toml.example` covers the equivalent manual deployment.

### Route B: Muse Cloudflare connector (OAuth)

1. Open Muse's connect link and authorize: https://agent.meta.ai/connectors/connect/cloudflare
2. Muse verifies the connection and runs a small write test; if the granted scope is read-only, re-authorize when prompted.
3. Run the same `tools/deploy.py` command as in Route A step 4 — with no token environment set, the tools automatically use the connector.

### Route C: Manual dashboard setup

Create the subdomain, D1 database, Worker, bindings, and secrets by clicking through the Cloudflare dashboard: [docs/self-managed.md](docs/self-managed.md) has the step-by-step list. Afterwards, give Muse D1 access via Route A step 2 (vault token) or Route B (connector), fill in `tools/config.json`, and continue with the common steps.

### Common steps: hook, webhook, verification

1. **Register the bot token with Muse.** Muse registers a `custom.telegram-bot` Secure Vault credential and shows a secure entry card; type the BotFather token there (it never reaches chat or disk). Muse confirms it with `tools/tg.py get-me`, then sets the bot's command menu and description (`tg.py set-commands`, `tg.py set-profile`) so no BotFather menu work is needed.
2. **Install the hook.** Copy `hook/telegram-queue.sh` to `~/hooks/scripts/telegram-queue.sh` (chmod 755) and register it with Muse's hook system: poll interval **5 seconds**, wake prompt from `hook/hook-prompt.md`. Dry-run first (empty queue → `silent`), then enable.
3. **Point Telegram at the Worker** (skip if you used `deploy.py --set-webhook`):

   ```bash
   python3 tools/tg.py set-webhook --url https://<worker>/tg-webhook --secret-file webhook-secret.txt
   python3 tools/tg.py get-webhook-info
   ```
4. **Verify end to end.** Send your bot a private message: instant ack → agent wakes within ~5 s → typing indicator → answer. `python3 tools/queue.py stats` should show the row moving `pending → processing → done`. Then test a group @mention, and confirm a stranger's private chat is ignored.
5. **Optional: Worker-side instant ack.** Add the `BOT_TOKEN` secret to the Worker (dashboard → Worker → Settings → Variables, or `wrangler secret put BOT_TOKEN`) so the ack is sent by the Worker itself before the agent wakes. Redeploys preserve it (`keep_bindings`).

## Usage

**Talking to the bot**

- Private chat (owner): full Muse access — ask anything, send photos/documents/voice (the agent downloads and inspects them).
- Groups: @mention the bot or reply to its messages. Everyone can ask questions; only the owner can direct actions.
- Command menu (`setMyCommands`): `/start`, `/help`, `/status`, `/whoami`, plus owner-only `/allow <user_id>`, `/deny <user_id>`, `/list`. Commands work in private chats and when addressed to the bot in groups.

**Operating the bridge**

```bash
python3 tools/doctor.py                 # full health check with fix hints
python3 tools/queue.py stats            # queue counts by status
python3 tools/tg.py get-webhook-info    # Telegram-side delivery status
python3 tools/queue.py cleanup --days 7 # delete finished rows older than a week
python3 tools/deploy.py --bot-username <u> --bot-id <id> --owner-ids <id>  # redeploy after changes
```

- **Pause**: disable the hook in Muse; messages keep queueing safely in D1. **Resume**: enable it; the backlog drains in order.
- **Rollback**: `tools/tg.py delete-webhook` stops delivery immediately; disable the hook; optionally delete the Worker and D1 database.

## Configuration

**Environment variables** (`.env` or shell; see `.env.example`)

| Variable | Meaning |
|---|---|
| `CF_API_TOKEN` | Your Cloudflare API token (direct mode). Unset → Muse connector mode |
| `CF_ACCOUNT_ID` | Cloudflare account id (direct mode; also auto-discovered when possible) |
| `CF_VIA_VAULT=1` | Inside Muse: use the `custom.cloudflare` vault credential instead of a raw token |
| `BOT_TOKEN` | Optional, your machine only: enables `deploy.py --set-webhook` |

**`tools/config.json`** (written by `deploy.py`, git-ignored; ids and URLs only, no secrets)

| Field | Meaning |
|---|---|
| `d1_id` / `account_id` | D1 database UUID / Cloudflare account id |
| `worker_name` / `worker_base_url` | Worker script name and its `https://…workers.dev` URL |
| `bot_id` / `bot_username` | Telegram bot identity (username without @) |
| `owner_ids` | Numeric Telegram user ids with owner access |

**Worker bindings** (set by `deploy.py` or manually)

| Binding | Type | Meaning |
|---|---|---|
| `DB` | D1 | The queue database |
| `WEBHOOK_SECRET` | secret | Shared secret checked against Telegram's `X-Telegram-Bot-Api-Secret-Token` header |
| `BOT_TOKEN` | secret (optional) | Enables Worker-side instant ack |
| `OWNER_IDS`, `BOT_USERNAME`, `BOT_ID` | vars | Filtering and identity |

## Troubleshooting

Run `python3 tools/doctor.py` first — it pinpoints token, permission, config, and Worker problems with fix hints. Common cases (409 webhook/polling conflicts, missing workers.dev subdomain, silent queue, duplicate replies, token rejection) are covered in [docs/troubleshooting.md](docs/troubleshooting.md).

## Development

```bash
node worker/test.mjs                       # Worker unit tests
python3 -m unittest discover -s tests -v   # helper, claim-SQL, doctor and direct-mode tests
```

Repository layout: `worker/` (Worker + schema + tests), `tools/` (deploy, doctor, queue, tg, cf_api), `hook/` (hook script + agent prompt), `tests/`, `docs/` ([architecture](docs/architecture.md), [self-managed guide](docs/self-managed.md), [code review](docs/review.md), [troubleshooting](docs/troubleshooting.md), [multiple bridges](docs/multi-bridge.md), [how it works](docs/how-it-works.md), [API key setup](docs/cloudflare-key-setup.md), [Workers & Pages / fork import](docs/workers-pages-setup.md)). CI runs both test suites on every push.

## Security

- Webhook requests without the secret header are rejected (constant-time comparison).
- `/peek` is public by design (Muse hooks run without connector credentials) but returns **counts only**, never message content.
- Queue access uses your scoped API token or the connector's OAuth credentials; no Cloudflare token is stored in files or git. Keep `.env` and `webhook-secret.txt` private (both git-ignored).
- Only numeric `user_id`s in `OWNER_IDS` get owner treatment; usernames and self-claims prove nothing. Non-owners are limited to Q&A — see `hook/hook-prompt.md`.
- Message text lives in D1 until cleanup; protect the Cloudflare account (2FA) and the API token (scope + TTL) accordingly. If a token leaks, revoke it in the dashboard and issue a new one — the queue and Worker are unaffected.

## License

MIT — see [LICENSE](LICENSE).
