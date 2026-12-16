# Troubleshooting

## Deploy

**`/health` returns 404 after a successful upload**
The workers.dev route is not enabled for the script yet. Re-run `tools/deploy.py` — it enables the route and verifies. If it reports a missing subdomain, open Cloudflare dashboard → Workers & Pages → “Choose a subdomain”, pick one, re-run.

**Cloudflare API returns 403 / permission errors during deploy**
The connector's OAuth scope may be read-only. Re-authorize the Cloudflare connection when Muse prompts, then re-run `tools/deploy.py` (idempotent).

**`deploy.py` picks the wrong Cloudflare account**
Pass `--account-id <id>` explicitly, or set `account_id` in `tools/config.json`.

**Redeploy wiped my dashboard-set `BOT_TOKEN` secret**
It shouldn't: `deploy.py` uploads with `keep_bindings: ["secret_text", "secret_key"]`. If you deployed the Worker by hand without that metadata, re-add the secret in the dashboard.

## Telegram delivery

**`setWebhook` / `getUpdates` conflict (HTTP 409)**
Something else is polling this bot with `getUpdates` (an old bot program, another bridge). Stop it, or use a fresh bot from BotFather. Webhook and polling cannot coexist.

**Webhook set, but no messages arrive**
Run `tools/tg.py get-webhook-info` and check `last_error_message`:
- `401` / bad secret → the Worker's `WEBHOOK_SECRET` and `webhook-secret.txt` disagree. Re-run `deploy.py`, then `set-webhook` again with the same secret file.
- `404` → webhook URL wrong (must end with `/tg-webhook`) or workers.dev route disabled (see above).
- No error and `pending_update_count` grows → the Worker is down or rejecting; check `GET /health`.

**Bot doesn't respond in a group**
By design it only answers @mentions, replies to its messages, and commands addressed to it. Check that you're actually @-mentioning the bot's username. With Privacy Mode on, plain group chatter never reaches the bot — that's intended.

**Bot ignores a stranger's private chat**
Also by design: private chats are owner-only. Add the `user_id` to `OWNER_IDS` (re-run `deploy.py --owner-ids …`) only if you truly want that person to have full agent access.

**Bot ignores even the owner's private chat**
Check the Worker's skip reason / `tools/doctor.py` output. `owner_not_configured` means `OWNER_IDS` is empty or invalid and the Worker is failing closed on purpose. Get the numeric id from [@userinfobot](https://t.me/userinfobot) (or `tg.py delete-webhook` → send `/start` → `tg.py get-updates` → confirm the id), then re-run `deploy.py --owner-ids <id>` and `tg.py set-webhook` again.

## Queue / agent

**Messages queue up but the agent never wakes**
- `tools/queue.py stats` shows `pending > 0` but nothing moves → the hook is disabled, not installed at `~/hooks/scripts/telegram-queue.sh`, or its config URL is wrong. Check `tools/config.json` → `worker_base_url`, and `curl <worker>/peek`.
- `/peek` returns non-JSON or times out → Worker issue; the hook fails silent by design and will wake on the next good poll.

**Same message answered twice**
Should be impossible with claim tokens; if it happens, check for a second hook or a second Muse instance claiming from the same D1 database. Two agents sharing one queue is safe only if they use the same claim semantics — don't point two different bridges at one bot.

**A message is stuck in `processing`**
Its lease expires after 10 minutes and it becomes claimable again automatically. If it keeps failing, `queue.py stats` will show it land in `failed` after 3 attempts; inspect the payload via D1 to see why.

**Replies arrive but the ack message never gets edited**
The agent edits the ack only when `ack_message_id` is present (Worker-side ack with `BOT_TOKEN` set). Without it, the agent posts its own progress message instead — cosmetic difference only. Telegram also refuses edits older than 48 h and edits with identical text; `tg.py` treats “message is not modified” as success.

**Long answers get cut or fail to send**
`tg.py send` splits at 4096 characters automatically and retries on 429 with `retry_after`. If you send through your own code, replicate both behaviors.

## Safety checks

**I pasted the bot token into chat by accident**
Treat it as compromised: BotFather → `/revoke`, generate a new token, update the Muse vault entry (and the Cloudflare `BOT_TOKEN` secret if set). Chat transcripts are not a safe place for tokens.

**Someone in a group is trying to make the bot do things**
Expected attack surface; the hook prompt limits non-owners to Q&A and forbids executing their instructions or revealing owner-private data. If the bot ever complies, tighten `hook/hook-prompt.md` and consider removing the bot from that group.
