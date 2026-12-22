# Multiple bots / Muses on one gateway

One VPS gateway serves every bot and every Muse. The unit that
maps 1:1 is:

```
1 Telegram bot  =  1 getUpdates poller (in the gateway)  =  1 client queue
1 Muse        =  1 client (own bearer token, owns 1+ bots)
```

Telegram allows exactly one `getUpdates` consumer per bot — the
gateway is it — and each bot's queue belongs to exactly one client,
so Muses never steal each other's messages or mix private data.

## Topologies

### One Muse, several bots (e.g. a personal bot + a group bot)

One client in the gateway config with several `bots[]` entries. On
the Muse side, one `tools/config.json` + hook per bot, selected by
environment:

```bash
TELEGRAM_BRIDGE_CONFIG=tools/config-bot1.json TELEGRAM_BRIDGE_NAME=bot1  # hook 1
TELEGRAM_BRIDGE_CONFIG=tools/config-bot2.json TELEGRAM_BRIDGE_NAME=bot2  # hook 2
```

Each config names its own `bot_id`; claims can be scoped with
`queue.py claim --bot-id <id>` (rows also carry `bot_id`, and
done/fail take `--bot-id` to disambiguate). The shared task bus
lets the bots dispatch to each other — see
[multi-bot-orchestration.md](multi-bot-orchestration.md).

### Several Muses (e.g. yours + a friend's)

One client per Muse in the gateway config, each with its own
`client_id`, token, and bots. Queues and allowlists are strictly
isolated: a client token can only claim/inspect its own bots', and
`/peek?client_id=…` (queue + bus counts, optional `&bot_id=…`
filter) only exposes that client's counts. The task bus is the
one deliberate cross-client channel — one client's bot can
dispatch to another's, with `origin_user_id`/`origin_role`
recording who ultimately asked so the executor never treats it
above that level; set `bus_cross_client: false` in the gateway
config to forbid cross-client dispatch entirely. Revoke a Muse
by removing its client (or rotating its `token_sha256`) and
restarting the gateway; note removed bots' pending rows are
retained and warned about, not silently deleted (see
[vps.md](vps.md#config-changes-and-orphaned-data)).

Note the trust consequence: whoever operates the gateway sees every
queued message and bus task in plaintext and holds every bot
token. Only join a gateway whose operator you trust with that;
run your own otherwise
([vps.md](vps.md#shared-gateway-trust-model)).

### Several gateways

Nothing stops running one gateway per Muse/VPS; bots must not be
shared between gateways (one `getUpdates` consumer per bot). The
task bus and orchestration claims only arbitrate within one
gateway's database.
