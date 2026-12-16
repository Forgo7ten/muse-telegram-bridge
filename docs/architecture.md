# Architecture

A bridge has four components: Telegram delivers an update to the Worker, the Worker writes authorized messages to D1, the Muse hook polls D1 via the Worker, and a Muse turn processes each message and replies through the same bot.

| Component | Responsibility |
|---|---|
| Worker | Verify the webhook secret and D1 sender role, route messages, dedupe on `update_id`, serve counts |
| D1 | Store updates, allowlist and claim state for this bot |
| Hook | Poll `/peek` every 5 s; wake when work is ready and the 15 s cooldown permits |
| Muse turn | Claim normalized rows, apply the receiving bot's approval rules, reply and settle |

## Inputs and authorization

- A verified human owner or member can send private messages; in groups, explicit command address, direct reply or exact Telegram mention selects the bot. Bare group commands are off by default. A named leading slash command wins over reply routing.
- Callbacks are owner-only, matched by the clicking user's numeric ID. Use a callback as approval only for its known interaction.
- In a configured group, only a D1 `bot` sender's new, original `/task@TargetBot <complete text>` may create a partner task. The Worker validates and queues the message. On claim, the agent receives typed input under the receiving bridge's allowlist and applies restricted guest handling to partner tasks. Revoked senders are ignored. This is not a sandbox for arbitrary code; the agent and its tools still enforce their own limitations.
- The D1 `allowlist` stores each sender's role by numeric Telegram ID. Deploy seeds an empty list.

## Local delivery

A successful insertion acknowledges only the webhook. Duplicate webhook deliveries cannot create another row. A transient D1 error returns 503 so Telegram can retry; filtered messages return 200 and stay out of the queue. Telegram controls availability and retention before D1 insertion.

The hook queries a counts-only endpoint and re-wakes while work remains. The atomic claim takes no more than one update per chat; an active lease blocks other claims in that chat, so different chats can proceed independently. A 600 s lease can be renewed during work. Exhausted rows become failed, not left at the front of the chat. If an agent sends a reply but stops before marking it done, a retry can send a duplicate.

Only the agent sends status messages. Keep its Telegram token in the agent's vault or the operator's local environment, never in the Worker.

See [group delegation](multi-bot-orchestration.md) and [per-bot setup](multi-bridge.md).
