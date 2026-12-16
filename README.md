# muse-telegram-bridge

[![CI](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare-Workers%20%2B%20D1-orange.svg)](https://workers.cloudflare.com/)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)

Connect a Telegram Bot to [Muse](https://muse.ai) (Meta's personal AI agent) through a Cloudflare Worker + D1 message queue — **no server of your own to run or maintain**.

[中文说明](README.zh-CN.md)

**Group delegation:** Send `/task@TargetBot <complete task>` in the group. The target bot processes the task and replies to the dispatch. [Setup](docs/multi-bot-orchestration.md)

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

Telegram sends updates to the Cloudflare Worker. The Worker verifies and queues authorized messages in D1. The Muse hook checks the queue independently of the agent VM and wakes an agent when work is ready. The agent claims rows, replies through the Telegram Bot API, and closes them.

## Features

- **No server to maintain** — Cloudflare Worker + D1 only; a 5-second poll interval uses about 17,280 requests/day per bridge.
- **Self-managed friendly** — deploy with your own scoped Cloudflare API token via one script (`tools/deploy.py`), diagnose with `tools/doctor.py`; or use Muse's OAuth connector, or configure everything manually in the dashboard.
- **One acknowledgment** — the agent can send a status message and edit it with progress and the final answer.
- **Group-safe** — in groups the bot only answers @mentions, replies to its own messages, and commands addressed to it. Bot Privacy Mode stays on.
- **Whitelist + trust tiers** — only numeric IDs in the local D1 allowlist reach the agent. Owners, members and partner bots have separate roles; only owners can maintain the list from Telegram. Deploy seeds an empty list, not an existing one.
- **Durable queue** — Telegram redelivery is deduplicated by update ID. Claim tokens and renewable 10-minute leases separate turns per chat; an interrupted turn can retry when its lease expires.
- **Secret hygiene** — store tokens in your local environment or Muse's Secure Vault. Keep them out of chat and Git.

## Architecture

| Component | Role |
|---|---|
| `worker/worker.js` | Verifies webhook, filters by numeric D1 role and destination, dedupes in the local queue, serves counts via `/peek` |
| D1 `updates` table | Durable queue: `pending → processing → done/failed`, claim tokens, leases, retries |
| `hook/telegram-queue.sh` | Muse hook: polls `/peek` every 5 s, wakes the agent when work is claimable (15 s cooldown, always emits a silent/wake decision) |
| `hook/hook-prompt.md` | Standing instructions for the woken agent turn (claim → reply → done, trust tiers) |
| `tools/deploy.py` | Idempotent deployment: D1 + schema, Worker upload, workers.dev route, config, verification; optional `--set-webhook` |
| `tools/doctor.py` | Diagnosis: token validity, permissions, config, Worker health, queue stats (`--write-test` proves write access) |
| `tools/queue.py` | Agent-side queue client (claim / touch / done / fail / stats / cleanup) |
| `tools/tg.py` | Telegram Bot API helper (send, dispatch, edit, typing, media download, webhooks and bot profile) |
| `tools/cf_api.py` | Cloudflare API access layer: Muse connector mode, or direct mode with your API token |

Details: [docs/architecture.md](docs/architecture.md); message-flow walkthrough: [docs/how-it-works.md](docs/how-it-works.md).

## Requirements

- **Muse** with this repository in the workspace (`~/workspace/muse-telegram-bridge`).
- **A free Cloudflare account** — no card, no custom domain. Enable two-factor authentication (the D1 queue stores message text). The account needs a `workers.dev` subdomain (one dashboard click if missing).
- **A dedicated Telegram bot** from [@BotFather](https://t.me/BotFather) (`/newbot`). Use a fresh bot: webhook delivery and `getUpdates` polling conflict (HTTP 409). Keep **Privacy Mode on** (default).
- **Your numeric Telegram user id, found before deploying** — ask [@userinfobot](https://t.me/userinfobot), or send your new bot `/start` and run `python3 tools/tg.py get-updates` (works only before the webhook is set), then confirm which numeric id is yours. Initialize the D1 allowlist before enabling the webhook; an empty list admits nobody.
- For script runs on your own machine: **Python 3.10+** (standard library only, nothing to install).

## Installation

Provision a dedicated D1 for each bot (for example, `--d1-name muse-telegram-dev-b`). The deployment applies `worker/schema.sql` and initializes an empty allowlist.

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
4. **Verify end to end.** Send a private message from the owner, check the agent replies and marks it done, then try `/ask@ThisBot` in a group. Unknown senders should not appear in the queue.

## Usage

**Talking to the bot**

- Private chat (owner): full Muse access — ask anything, send photos/documents/voice (the agent downloads and inspects them).
- Groups: owners and members can use an addressed command such as `/ask@ThisBot` or reply to the bot. Owners can explicitly delegate a group-safe task to a partner bot.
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

## Configuration

**Environment variables** (`.env` or shell; see `.env.example`)

| Variable | Meaning |
|---|---|
| `CF_API_TOKEN` | Your Cloudflare API token (direct mode). Unset → Muse connector mode |
| `CF_ACCOUNT_ID` | Cloudflare account id (direct mode; also auto-discovered when possible) |
| `CF_VIA_VAULT=1` | Inside Muse: use the `custom.cloudflare` vault credential instead of a raw token |
| `BOT_TOKEN` | Local Telegram Bot API credential for `tg.py` or `deploy.py --set-webhook` |

**`tools/config.json`** (written by `deploy.py`, git-ignored; ids and URLs only, no secrets)

| Field | Meaning |
|---|---|
| `d1_id` / `account_id` | D1 database UUID / Cloudflare account id |
| `worker_name` / `worker_base_url` | Worker script name and its `https://…workers.dev` URL |
| `bot_id` / `bot_username` | Telegram bot identity (username without @) |

**Worker bindings** (set by `deploy.py` or manually)

| Binding | Type | Meaning |
|---|---|---|
| `DB` | D1 | The queue database |
| `WEBHOOK_SECRET` | secret | Shared secret checked against Telegram's `X-Telegram-Bot-Api-Secret-Token` header |
| `BOT_USERNAME`, `BOT_ID`, `STRICT_COMMANDS`, `PARTNER_CHAT_IDS` | vars | Identity and group routing; roles come from D1 |

## Troubleshooting

Run `python3 tools/doctor.py` first — it pinpoints token, permission, config, and Worker problems with fix hints. Common cases (409 webhook/polling conflicts, missing workers.dev subdomain, silent queue, duplicate replies, token rejection) are covered in [docs/troubleshooting.md](docs/troubleshooting.md).

## Development

```bash
node --test worker/test.mjs                       # Worker unit tests
python3 -m unittest discover -s tests -v   # helper, claim-SQL, doctor and direct-mode tests
```

Repository layout: `worker/` (Worker + schema + tests), `tools/` (deploy, doctor, queue, tg, cf_api), `hook/` (hook script + agent prompt), `tests/`, `docs/` ([architecture](docs/architecture.md), [self-managed guide](docs/self-managed.md), [group delegation](docs/multi-bot-orchestration.md), [troubleshooting](docs/troubleshooting.md), [multiple bridges](docs/multi-bridge.md), [how it works](docs/how-it-works.md), [API key setup](docs/cloudflare-key-setup.md), [Workers & Pages / fork import](docs/workers-pages-setup.md)). CI runs both test suites on every push.

## Security

- Webhook requests without the secret header are rejected (constant-time comparison).
- `/peek` is public by design (Muse hooks run without connector credentials) but returns **counts only**, never message content.
- Queue access uses your scoped API token or the connector's OAuth credentials; store credentials in the vault or your local environment. Keep local `.env` and `webhook-secret.txt` private and out of Git.
- Owner access requires the owner role in the D1 allowlist. Members and partner bots do not inherit owner authority.
- Message text lives in D1 until cleanup; protect the Cloudflare account (2FA) and the API token (scope + TTL) accordingly. If a token leaks, revoke it in the dashboard and issue a new one — the queue and Worker are unaffected.

## License

MIT — see [LICENSE](LICENSE).
