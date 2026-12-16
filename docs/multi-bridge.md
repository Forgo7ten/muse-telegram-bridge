# Set up multiple Telegram bridges

Provision a Worker, a D1 queue and a Muse consumer for each Telegram bot:

```
1 Telegram bot  =  1 webhook  =  1 Worker + 1 D1 queue  =  1 Muse
```

Configure one webhook and one Muse consumer for each bot. Assign a distinct D1 queue to each bridge to keep message and role data scoped correctly.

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

### One bot, several people

Assign the owner and member roles in the bridge's D1 allowlist. Group members use the guest tier. Set up a separate bot, queue and webhook for each distinct Muse.

For group collaboration, follow the [direct dispatch setup](multi-bot-orchestration.md).

## Quota math (free tier, per Cloudflare account)

- Workers requests: 100k/day total. Each bridge's hook polling costs ~17k/day (5 s interval), so ~5 bridges fit comfortably; increase the poll interval for more.
- D1: 5 GB storage, 5M rows read/day, 100k rows written/day — message queues are far below this.
- Worker scripts: 100 per account on the free plan — not a practical limit here.

## What stays per-bridge

Configure a webhook secret, D1 queue and allowlist, bot credential, hook state and Muse-side config for each bridge.
