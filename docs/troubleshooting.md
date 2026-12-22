# Troubleshooting

Gateway deployment and day-to-day failures are covered in
[vps.md](vps.md#troubleshooting) (409 conflicts, hook never wakes,
`unauthorized`, `bot_not_owned_by_client`, stale claims, instant
ack). This page covers the Muse side and Telegram delivery.

## First checks

```bash
python3 tools/doctor.py        # config, token, /health, /peek, auth stats,
                               # getMe identity, poller status (/api/status)
python3 tools/queue.py stats   # queue depth by status (this client)
curl https://bridge.example.com/health
curl 'https://bridge.example.com/peek?client_id=<your-client-id>'
journalctl -u muse-telegram-gateway -f   # on the VPS
```

## Hook

**dry-run says `config_missing`**
`tools/config.json` is missing or has no `gateway_base_url`. Write
it from `tools/config.example.json` (see
[vps.md](vps.md#connect-a-muse)). Only the current config format is
accepted — unknown keys are rejected by the tools, not ignored.

**dry-run says `peek_failed`**
The gateway is unreachable from the Muse VM or returned non-JSON.
Check the domain resolves, HTTPS on 443 works from outside, and the
reverse proxy forwards to the gateway (`curl …/health`). Muse VMs
egress through a proxy: bare IPs and custom ports are unreliable.

**Hook wakes but the agent finds no rows**
Another turn already claimed them (normal under bursts), or the
rows belong to a sibling bot of the same client — claim with
`queue.py claim --bot-id <id>` to scope to one bot.

**Messages queue but nobody wakes**
Check `hooks.logs` for the hook's decisions and that the hook is
enabled; stale `processing` rows re-wake after the 10-minute lease
plus the hook's stale-claim window.

## Telegram delivery

**`getUpdates` 409 Conflict in gateway logs**
A webhook is still set for that bot, or another poller is running.
Run `python3 tools/tg.py delete-webhook`, confirm with
`tg.py get-webhook-info`, and stop any other bot program using the
same token. The gateway never deletes webhooks itself.

**Bot ignores group messages**
Privacy Mode is on (keep it on): the bot only receives messages
directed at it — @mention, reply to the bot, or `/cmd@thisbot`.
Also check the sender is whitelisted (`queue.py allowlist list
--bot-id <id>`) and, with `strict_commands`, that commands carry
the `@thisbot` suffix. Messages posted as an anonymous admin
(`sender_chat`, no numeric `user_id`) are always dropped — post
under your personal identity instead.

**Bot replies twice after an edit**
Edited messages are admitted like new ones, so editing an
already-answered message (e.g. adding an @mention) can wake the
agent again. Expected behavior, not a dedupe failure.

**Bot ignores private messages**
The sender is not whitelisted for that bot, or the bot has no
owner configured (gateway refuses to start — fail closed). Check
`owner_ids` in the gateway config and the allowlist.

**Replies fail / 429**
`tools/tg.py` is 429-aware and splits long messages; persistent
failures usually mean the bot token in Muse's Secure Vault was
rotated without updating the gateway config (or vice versa) — the
token lives in both places, rotate both.

## Queue / bus tools

**`unauthorized`**
Client token mismatch: `token_sha256` in the gateway config must be
the sha256 of the exact token string (no trailing newline —
`printf %s`, not `echo`).

**`missing_bot_id` / `bot_not_owned_by_client`**
`done`/`fail`/`touch`/`allowlist` require `--bot-id` (update_id is
only unique per bot), and it must be one of this client's bots.

**`claim_lost_or_row_missing`**
The 10-minute lease expired and another turn owns the row. Do not
resend the reply; `touch` during long work to keep the lease.

**Bus task never wakes the worker**
Check the bus counts in `/peek?client_id=…` (add `&bot_id=<id>`
to scope to one bot) and `bus.py stats --bot-id <id>`; the
`to_bot` must be a bot configured on the gateway, the worker's
hook must be enabled, and — for dispatch across clients — the
gateway must not have `bus_cross_client: false`.

**Gateway warns about orphaned/pending rows for a removed bot**
Removing a bot/client from the config retains its pending rows
and logs a warning instead of deleting queued messages. Re-add
the bot to make them claimable, or clear them manually after a
backup — see [vps.md](vps.md#config-changes-and-orphaned-data).
Backups must use `sqlite3 .backup` / `VACUUM INTO`; never `cp`
the live WAL database.
