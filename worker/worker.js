// muse-telegram-worker v2
//
// Receive/process split for a Telegram bot:
//   Telegram --webhook--> this Worker --insert--> D1 queue
//   Muse hook (5s poll of /peek) wakes an agent turn
//   Agent claims rows from D1, replies via Telegram Bot API, marks done
//
// Routes:
//   POST /tg-webhook  Telegram webhook. Validates X-Telegram-Bot-Api-Secret-Token,
//                     dedupes on update_id (INSERT OR IGNORE), stores raw JSON.
//                     Optional instant ack (typing + status message) when a
//                     BOT_TOKEN secret is configured AND the sender qualifies
//                     (owner private chat, or a group message directed at the bot).
//   GET  /peek        Counts only (no message content): pending, stale
//                     processing, max_update_id, oldest_received_at.
//   GET  /health      {ok:true}
//
// Bindings:
//   DB             D1 database
//   WEBHOOK_SECRET secret_text, shared with Telegram setWebhook secret_token
//   BOT_TOKEN      secret_text, OPTIONAL (enables instant ack)
//   OWNER_IDS      plain_text, comma-separated Telegram user ids, e.g. "123,456"
//   BOT_USERNAME   plain_text, without "@" (group mention detection)
//   BOT_ID         plain_text, numeric bot id (group reply detection)

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i++) diff |= ab[i] ^ bb[i];
  return diff === 0;
}

function messageOf(update) {
  return (
    update.message ||
    update.edited_message ||
    update.channel_post ||
    (update.callback_query && update.callback_query.message) ||
    update.my_chat_member ||
    update.chat_member ||
    null
  );
}

function parseIds(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)
    .map(Number)
    .filter((n) => Number.isInteger(n) && n > 0);
}

function ownerIds(env) {
  return parseIds(env.OWNER_IDS);
}

// Whitelist roles: Map<user_id, "owner"|"member">. Sources: the D1
// allowlist table (runtime-maintained), then env OWNER_IDS /
// ALLOWED_IDS (deploy-time seed; env wins on conflicts). Cached for
// 30 s so /allow takes effect within half a minute without a D1 read
// on every webhook. An empty map means bootstrap mode: private chats
// are admitted so the first owner can be identified, and the agent
// still gates every reply.
let rolesCache = { at: 0, roles: null, key: "" };
async function loadRoles(env) {
  const now = Date.now();
  const key = `${env.OWNER_IDS || ""}|${env.ALLOWED_IDS || ""}|${env.PARTNER_BOT_IDS || ""}`;
  if (rolesCache.roles && rolesCache.key === key && now - rolesCache.at < 30_000) return rolesCache.roles;
  const roles = new Map();
  try {
    const res = await env.DB.prepare("SELECT user_id, role FROM allowlist").all();
    for (const row of res.results || []) {
      if (Number.isInteger(row.user_id)) {
        roles.set(row.user_id, row.role === "owner" || row.role === "bot" ? row.role : "member");
      }
    }
  } catch (e) {
    // Table may not exist on a pre-allowlist deployment; env still applies.
  }
  for (const id of parseIds(env.ALLOWED_IDS)) roles.set(id, "member");
  for (const id of parseIds(env.PARTNER_BOT_IDS)) roles.set(id, "bot");
  for (const id of ownerIds(env)) roles.set(id, "owner");
  rolesCache = { at: now, roles, key };
  return roles;
}

function roleOf(roles, userId) {
  return typeof userId === "number" ? roles.get(userId) || null : null;
}

// The Worker is a dumb forwarder: a group message is forwarded when it
// is directed at this bot (reply to it, a command addressed to it, or
// an @mention of it). Who *acts* on a multi-bot message is decided by
// the agents through the task-bus orchestration claim, not by parsing
// mention order here — semantics ("bot2, ask bot1 to…") beat offsets.
function directedAtBot(msg, env) {
  if (!msg) return false;
  const username = String(env.BOT_USERNAME || "").toLowerCase();
  const botId = Number(env.BOT_ID || 0);
  const replyFrom = msg.reply_to_message && msg.reply_to_message.from;
  if (replyFrom && ((botId && replyFrom.id === botId) ||
      (username && String(replyFrom.username || "").toLowerCase() === username))) {
    return true;
  }
  if (!username) return false;
  const text = String(msg.text || msg.caption || "");
  if (text.toLowerCase().includes("@" + username)) return true;
  const entities = msg.entities || msg.caption_entities || [];
  for (const e of entities) {
    if (e.type === "mention" || e.type === "bot_command") {
      const slice = text.slice(e.offset, e.offset + e.length).toLowerCase();
      if (slice.includes("@" + username)) return true;
      // A bare "/command" reaches every bot in the group; with
      // STRICT_COMMANDS=1 only the /cmd@thisbot form counts.
      if (e.type === "bot_command" && !slice.includes("@") && env.STRICT_COMMANDS !== "1") return true;
    }
  }
  return false;
}

// Admission control: decide whether an update enters the queue at all.
// Returns a skip reason, or null to admit. Only whitelisted senders
// (owner or member, by numeric from.id) are admitted — everyone else
// is dropped here, before queueing, so stranger spam cannot wake the
// agent; skipped updates still get a 200 so Telegram does not retry
// them. Usernames and display names are mutable and never trusted.
// Fail closed: an empty whitelist (misconfiguration) drops private
// chats, callbacks, and group messages alike. Bootstrap the first
// owner by discovering their numeric id before deploying (e.g.
// @userinfobot) and seeding OWNER_IDS / the allowlist table.
async function admissionSkip(update, env, roles) {
  if (update.callback_query) {
    const from = update.callback_query.from;
    if (!roles.size) return "whitelist_not_configured";
    if (roleOf(roles, from && from.id) !== "owner") return "non_owner_callback";
    return null;
  }
  const msg = update.message || update.edited_message || null;
  if (!msg || !msg.chat) return "non_message_update";
  if (msg.from && msg.from.is_bot) {
    // Bot-to-bot traffic: bots are whitelisted like everyone else
    // (allowlist role 'bot', seeded by PARTNER_BOT_IDS or added with
    // /allow). Only whitelisted bots, only when directed at this bot
    // (Telegram delivers /cmd@thisbot and replies when Bot-to-Bot
    // Communication Mode is on).
    if (roles.get(msg.from.id) !== "bot") return "bot_not_whitelisted";
    if (msg.chat.type !== "group" && msg.chat.type !== "supergroup" && msg.chat.type !== "private") {
      return "unsupported_chat_type";
    }
    return directedAtBot(msg, env) || msg.chat.type === "private" ? null : "bot_not_directed";
  }
  if (!roles.size) return "whitelist_not_configured";
  const role = roleOf(roles, msg.from && msg.from.id);
  if (msg.chat.type === "private") {
    return role ? null : "not_whitelisted";
  }
  if (msg.chat.type === "group" || msg.chat.type === "supergroup") {
    if (!directedAtBot(msg, env)) return "group_not_directed";
    return role ? null : "not_whitelisted";
  }
  return "unsupported_chat_type";
}

function qualifiesForAck(update, env, roles) {
  const msg = update.message;
  if (!msg || !msg.chat || !msg.from || msg.from.is_bot) return false;
  if (!roleOf(roles, msg.from.id)) return false;
  if (msg.chat.type === "private") return true;
  if (msg.chat.type === "group" || msg.chat.type === "supergroup") {
    return directedAtBot(msg, env);
  }
  return false;
}

async function instantAck(update, env) {
  const msg = update.message;
  const api = "https://api.telegram.org/bot" + env.BOT_TOKEN;
  try {
    await fetch(api + "/sendChatAction", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ chat_id: msg.chat.id, action: "typing" }),
    });
  } catch (e) {
    // typing is cosmetic; never let it block the ack message
  }
  const ackRes = await fetch(api + "/sendMessage", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      chat_id: msg.chat.id,
      text: "收到，正在处理…",
      reply_parameters: { message_id: msg.message_id },
    }),
  });
  const ack = await ackRes.json();
  if (ack && ack.ok && ack.result && ack.result.message_id) {
    await env.DB.prepare("UPDATE updates SET ack_message_id = ? WHERE update_id = ?")
      .bind(ack.result.message_id, update.update_id)
      .run();
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/health") {
      return json({ ok: true });
    }

    if (request.method === "GET" && url.pathname === "/peek") {
      const now = Math.floor(Date.now() / 1000);
      const row = await env.DB.prepare(
        `SELECT
           SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
           SUM(CASE WHEN status = 'processing' AND claimed_at < ? THEN 1 ELSE 0 END) AS stale_processing,
           MAX(CASE WHEN status = 'pending' THEN update_id END) AS max_update_id,
           MIN(CASE WHEN status = 'pending' THEN received_at END) AS oldest_received_at
         FROM updates WHERE status IN ('pending', 'processing')`
      ).bind(now - 600).first();
      return json({
        ok: true,
        pending: (row && row.pending) || 0,
        stale_processing: (row && row.stale_processing) || 0,
        max_update_id: (row && row.max_update_id) || 0,
        oldest_received_at: row ? row.oldest_received_at : null,
      });
    }

    if (request.method === "GET" && url.pathname === "/bus-peek") {
      // Counts-only view of the multi-bot task bus for this bot.
      const now = Math.floor(Date.now() / 1000);
      const botId = Number(env.BOT_ID || 0);
      const db = env.BUS_DB || env.DB;
      let row = null;
      try {
        row = await db.prepare(
          `SELECT
             SUM(CASE WHEN to_bot = ? AND status = 'pending' THEN 1 ELSE 0 END) AS pending_tasks,
             SUM(CASE WHEN to_bot = ? AND status = 'processing' AND claimed_at < ? THEN 1 ELSE 0 END) AS stale_tasks,
             SUM(CASE WHEN from_bot = ? AND status = 'done' AND reported_at IS NULL THEN 1 ELSE 0 END) AS done_unreported,
             MAX(CASE WHEN to_bot = ? AND status = 'pending' THEN id END) AS max_task_id
           FROM bot_tasks WHERE status IN ('pending', 'processing', 'done')`
        ).bind(botId, botId, now - 600, botId, botId).first();
      } catch (e) {
        row = null; // bus table not deployed yet: report zeros
      }
      return json({
        ok: true,
        pending_tasks: (row && row.pending_tasks) || 0,
        stale_tasks: (row && row.stale_tasks) || 0,
        done_unreported: (row && row.done_unreported) || 0,
        max_task_id: (row && row.max_task_id) || 0,
      });
    }

    if (request.method === "POST" && url.pathname === "/tg-webhook") {
      const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
      if (!env.WEBHOOK_SECRET || !timingSafeEqual(secret, env.WEBHOOK_SECRET)) {
        return json({ ok: false, error: "bad secret" }, 401);
      }
      const contentLength = Number(request.headers.get("content-length") || 0);
      if (contentLength > 1_000_000) {
        return json({ ok: false, error: "payload too large" }, 413);
      }
      let update;
      try {
        update = await request.json();
      } catch (e) {
        return json({ ok: false, error: "bad json" }, 400);
      }
      if (!update || !Number.isInteger(update.update_id)) {
        return json({ ok: false, error: "no update_id" }, 400);
      }
      const m = messageOf(update);
      const chat = m && m.chat ? m.chat : null;
      // The acting user: for callback_query it is callback_query.from
      // (message.from would be the bot); for everything else the
      // message-like object's own `from` (covers edited_message and
      // my_chat_member, which a message-only lookup would miss).
      const from = update.callback_query
        ? update.callback_query.from || null
        : (m && m.from) || null;
      const roles = await loadRoles(env);
      const skip = await admissionSkip(update, env, roles);
      if (skip) return json({ ok: true, inserted: 0, skipped: skip });
      const res = await env.DB.prepare(
        `INSERT OR IGNORE INTO updates
           (update_id, chat_id, chat_type, user_id, payload, status, received_at)
         VALUES (?, ?, ?, ?, ?, 'pending', ?)`
      )
        .bind(
          update.update_id,
          chat && typeof chat.id === "number" ? chat.id : null,
          chat ? chat.type || null : null,
          from && typeof from.id === "number" ? from.id : null,
          JSON.stringify(update),
          Math.floor(Date.now() / 1000)
        )
        .run();
      const inserted =
        res && res.meta && typeof res.meta.changes === "number" ? res.meta.changes : null;

      // Instant ack only for a genuinely new row, so Telegram retries
      // never produce a second ack. Ack failure never fails the webhook.
      if (inserted === 1 && env.BOT_TOKEN && qualifiesForAck(update, env, roles)) {
        try {
          await instantAck(update, env);
        } catch (e) {
          // best effort only; the agent will ack when it wakes
        }
      }

      return json({ ok: true, inserted });
    }

    return json({ ok: false, error: "not found" }, 404);
  },
};
