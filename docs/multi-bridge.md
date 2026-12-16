# Multiple bridges: one Cloudflare account, several bots / Muses

Short answer: **a Cloudflare account is a container, not a 1:1 lock.** One account can host many bridges. The unit that maps 1:1:1 is:

```
1 Telegram bot  =  1 webhook  =  1 Worker + 1 D1 queue  =  1 Muse
```

Telegram allows exactly one webhook per bot, and each queue should have exactly one consuming Muse (claim tokens would prevent corruption, but two Muses sharing a queue would steal each other's messages and mix private data).

## Topologies

### One Muse, several bots (e.g. a personal bot + a group bot)

Deploy one Worker + D1 pair per bot, all in the same Cloudflare account:

```bash
python3 tools/deploy.py --bot-username bot_one --bot-id 111 --owner-ids <you> \
  --worker-name muse-telegram-worker --d1-name muse-telegram-queue
python3 tools/deploy.py --bot-username bot_two --bot-id 222 --owner-ids <you> \
  --worker-name muse-telegram-worker-2 --d1-name muse-telegram-queue-2 \
  --config-out tools/config-2.json --secret-file webhook-secret-2.txt
```

Then, per extra bridge:

- register its bot token as an additional vault credential (`custom.telegram-bot-2`, …) and run `tg.py` with `TELEGRAM_BOT_CREDENTIAL=custom.telegram-bot-2`;
- run `queue.py --config tools/config-2.json …` (or set `TELEGRAM_BRIDGE_CONFIG`);
- install a second hook registration whose script environment sets `TELEGRAM_BRIDGE_CONFIG` to that config and `TELEGRAM_BRIDGE_NAME=2` (each bridge gets its own state file and wake cooldown).

### Several Muses (different people), one Cloudflare account

Each person gets their own bot + Worker + D1 as above, and their own Muse consumes only its own queue. This works, but understand the trust boundary: **Cloudflare API tokens are account-scoped** — a token with D1: Edit can read every D1 database in the account, including other people's message queues. Sharing an account therefore means sharing administration. For family or a small trusted team that is usually fine; for unrelated users, give each person their own Cloudflare account (free) and their own token.

### One bot, several Muses — not supported

A bot has one webhook and one identity; replies come from the bot account. Pointing two Muses at one queue makes them compete for messages. If several people want to talk to *your* Muse in a group, that already works: they are guests (Q&A tier) of your bridge. If each person wants *their own* Muse, each needs their own bot.

## Quota math (free tier, per Cloudflare account)

- Workers requests: 100k/day total. Each bridge's hook polling costs ~17k/day (5 s interval), so ~5 bridges fit comfortably; increase the poll interval for more.
- D1: 5 GB storage, 5M rows read/day, 100k rows written/day — message queues are far below this.
- Worker scripts: 100 per account on the free plan — not a practical limit here.

## What stays per-bridge

Webhook secret, D1 queue contents, owner list, bot token, hook state, and Muse-side config are all per-bridge. Nothing is shared between bridges except the Cloudflare account (and its quota and admin trust).
