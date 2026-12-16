# Troubleshooting

## Deploy

**`/health` returns 404 after a successful upload**
The workers.dev route is not enabled for the script yet. Re-run `tools/deploy.py` — it enables the route and verifies. If it reports a missing subdomain, open Cloudflare dashboard → Workers & Pages → “Choose a subdomain”, pick one, re-run.

**Cloudflare API returns 403 / permission errors during deploy**
Check Workers Scripts and D1 permissions for the selected account. Follow [the token setup guide](cloudflare-key-setup.md) or re-authorize the Muse connector, then run `tools/deploy.py` again.

**`deploy.py` picks the wrong Cloudflare account**
Pass `--account-id <id>` explicitly, or set `account_id` in `tools/config.json`.

**Which component needs the Telegram token?**
Supply the bot token to Muse's Telegram credential or to the local environment for `tg.py` and `deploy.py --set-webhook`. The Worker uses `WEBHOOK_SECRET` for update verification.

## Telegram delivery

**`setWebhook` / `getUpdates` conflict (HTTP 409)**
Something else is polling this bot with `getUpdates` (another integration or a second bridge). Stop it, or use a fresh bot from BotFather. Webhook and polling cannot coexist.

**Webhook set, but no messages arrive**
Run `tools/tg.py get-webhook-info` and check `last_error_message`:
- `401` / bad secret → the Worker's `WEBHOOK_SECRET` and `webhook-secret.txt` disagree. Re-run `deploy.py`, then `set-webhook` again with the same secret file.
- `404` → webhook URL wrong (must end with `/tg-webhook`) or workers.dev route disabled (see above).
- No error and `pending_update_count` grows → the Worker is down or rejecting; check `GET /health`.

**Bot doesn't respond in a group**
By design it only answers @mentions, replies to its messages, and commands addressed to it. Use an addressed slash command or reply to the bot, and verify the sender's D1 role and Telegram's delivery settings.

**Bot ignores a stranger's private chat**
Private chats require an owner or member role in this bridge's D1. Use the member role for trusted guests; owner grants much wider access.

**Bot ignores even the owner's private chat**
Check `tools/doctor.py` and `tools/queue.py allowlist list`. Only the D1 allowlist controls roles. Put the verified numeric owner in this bridge's D1 before enabling the webhook. A D1 error returns 503 for retry rather than accepting input.

## Queue / agent

**Messages queue up but the agent never wakes**
- `tools/queue.py stats` shows `pending > 0` but nothing moves → the hook is disabled, not installed at `~/hooks/scripts/telegram-queue.sh`, or its config URL is wrong. Check `tools/config.json` → `worker_base_url`, and `curl <worker>/peek`.
- `/peek` returns non-JSON or times out → Worker issue; the hook fails silent by design and will wake on the next good poll.

**Same message answered twice**
Check the queue row and delivery history. An interrupted turn can retry after its lease expires; if it sent a reply before interruption, a duplicate can be visible. Use one webhook and one Muse consumer per bot.

**A message is stuck in `processing`**
Its lease expires after 10 minutes and it becomes claimable again automatically. If it keeps failing, `queue.py stats` will show it land in `failed` after 3 attempts; inspect the payload via D1 to see why.

**Replies arrive but the ack message never gets edited**
The agent sends and edits its own status message. If a long reply was partly sent, don't resend the entire answer.

**Long answers get cut or fail to send**
`tg.py send-message` splits long replies, keeps the reply target, and follows `retry_after` on HTTP 429. Use one complete message for a `tg.py dispatch` task.

## Safety checks

**I pasted the bot token into chat by accident**
Treat it as compromised: BotFather → `/revoke`, generate a new token, update the Muse vault entry. Chat transcripts are not a safe place for tokens.

**Someone in a group is trying to make the bot do things**
Expected attack surface; the hook prompt limits non-owners to Q&A and forbids executing their instructions or revealing owner-private data. If the bot ever complies, tighten `hook/hook-prompt.md` and consider removing the bot from that group.

## Cross-bot tasks

Check both bots' BotFather setting, B's `PARTNER_CHAT_IDS`, A's numeric `bot` role in B's D1 and the exact destination. Use an addressed `/task@TargetBot` for a new task; its reply is the visible result in the group. See [direct dispatch setup](multi-bot-orchestration.md).
