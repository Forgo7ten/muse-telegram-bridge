// Telegram webhook -> local D1 queue. No outbound calls or shared task bus.
const LEASE_SECS = 600;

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

function validId(value) {
  return Number.isSafeInteger(value) && value > 0;
}

function configUsername(env) {
  return String(env.BOT_USERNAME || "").toLowerCase();
}

function directedAtBot(msg, env) {
  const botId = Number(env.BOT_ID);
  const username = configUsername(env);
  const isText = typeof msg.text === "string";
  const text = (isText ? msg.text : msg.caption) || "";
  const entities = (isText ? msg.entities : msg.caption_entities) || [];
  // An explicit command at the start selects a single bot even if it also
  // replies to a different bot or mentions other bots in its body.
  const leading = /^\/[a-z0-9_]+@([a-z0-9_]+)(?=\s|$)/i.exec(text);
  if (leading && entities.some((e) => e.type === "bot_command" && e.offset === 0 && e.length === leading[0].length)) {
    return leading[1].toLowerCase() === username;
  }
  if (validId(botId) && msg.reply_to_message?.from?.id === botId) return true;
  for (const e of entities) {
    if (!Number.isInteger(e.offset) || !Number.isInteger(e.length) || e.offset < 0 || e.length < 1) continue;
    // Telegram entity offsets/lengths are UTF-16 units, as are JS string slices.
    const entity = text.slice(e.offset, e.offset + e.length).toLowerCase();
    if (e.type === "mention" && username && entity === "@" + username) return true;
    if (e.type === "bot_command") {
      const command = /^\/[a-z0-9_]+(?:@([a-z0-9_]+))?$/.exec(entity);
      if (command && (command[1] ? command[1] === username : env.STRICT_COMMANDS === "0")) return true;
    }
  }
  return false;
}

function isGroup(chat) {
  return chat && (chat.type === "group" || chat.type === "supergroup");
}

function allowedPartnerChat(chat, env) {
  return isGroup(chat) && Number.isSafeInteger(chat.id) && chat.id < 0 &&
    String(env.PARTNER_CHAT_IDS || "").split(",").some((value) => value.trim() === String(chat.id));
}

function isDirectTask(msg, env) {
  // A new, original, nonempty /task@TargetBot command is the only actionable
  // partner-bot message. Plain replies/results never trigger another turn.
  const match = typeof msg.text === "string" &&
    /^\/task@([a-z0-9_]+)[ \t\r\n]+([\s\S]+)$/i.exec(msg.text);
  return !!(match && match[1].toLowerCase() === configUsername(env) && match[2].trim());
}

async function admission(update, env) {
  const callback = update.callback_query;
  const msg = update.message || update.edited_message;
  const from = callback ? callback.from : msg?.from;
  const chat = callback ? callback.message?.chat : msg?.chat;
  if (!validId(from?.id) || (!callback && msg?.sender_chat)) return { skip: "no_direct_sender" };

  let kind;
  let allowedRoles;
  if (callback) {
    if (from.is_bot !== false) return { skip: "non_owner_callback" };
    kind = "callback";
    allowedRoles = ["owner"];
  } else if (from.is_bot === true) {
    if (!allowedPartnerChat(chat, env)) return { skip: "partner_chat_not_allowed" };
    if (from.id === Number(env.BOT_ID) || !update.message || msg.forward_origin ||
        msg.reply_to_message?.from?.is_bot === true || !isDirectTask(msg, env)) {
      return { skip: "not_direct_partner_task" };
    }
    kind = "partner_task";
    allowedRoles = ["bot"];
  } else {
    if (from.is_bot !== false || !chat || (chat.type !== "private" && !isGroup(chat))) {
      return { skip: "unsupported_chat_type" };
    }
    if (isGroup(chat) && !directedAtBot(msg, env)) return { skip: "group_not_directed" };
    kind = "human";
    allowedRoles = ["owner", "member"];
  }

  // Only one effective source of truth. A D1 failure throws; the webhook
  // sends 503 so Telegram can retry rather than silently discarding input.
  const row = await env.DB.prepare("SELECT role FROM allowlist WHERE user_id = ?")
    .bind(from.id).first();
  const role = row?.role;
  if (!allowedRoles.includes(role)) return { skip: "not_whitelisted" };
  return { kind, role, chat, from };
}

const PEEK_SQL = `
  SELECT COUNT(CASE WHEN u.status = 'pending' THEN 1 END) AS pending,
         COUNT(CASE WHEN u.status = 'processing' AND COALESCE(u.claimed_at, 0) < ?1 THEN 1 END) AS stale_processing,
         COUNT(CASE WHEN (u.status = 'pending' OR COALESCE(u.claimed_at, 0) < ?1)
           AND NOT EXISTS (
             SELECT 1 FROM updates AS active
             WHERE active.chat_id IS u.chat_id AND active.status = 'processing'
               AND COALESCE(active.claimed_at, 0) >= ?1
           ) THEN 1 END) AS ready
  FROM updates AS u WHERE u.status IN ('pending', 'processing')
`;

async function webhook(request, env) {
  if (!env.WEBHOOK_SECRET || !timingSafeEqual(
    request.headers.get("x-telegram-bot-api-secret-token"), env.WEBHOOK_SECRET,
  )) return json({ ok: false, error: "bad secret" }, 401);

  if (Number(request.headers.get("content-length")) > 1_000_000) {
    return json({ ok: false, error: "payload too large" }, 413);
  }
  let update;
  try {
    update = await request.json();
  } catch {
    return json({ ok: false, error: "bad json" }, 400);
  }
  if (!validId(update?.update_id)) return json({ ok: false, error: "bad update_id" }, 400);

  try {
    const accepted = await admission(update, env);
    if (accepted.skip) return json({ ok: true, inserted: 0, skipped: accepted.skip });
    const { kind, role, chat, from } = accepted;
    // The local uniqueness key covers Telegram's retries. Route/role are
    // bridge-generated columns, not part of the message supplied by Telegram.
    const result = await env.DB.prepare(
      `INSERT OR IGNORE INTO updates
         (update_id, chat_id, chat_type, user_id, kind, sender_role, payload, received_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
    ).bind(
      update.update_id, Number.isSafeInteger(chat?.id) ? chat.id : null,
      chat?.type || null, from.id, kind, role, JSON.stringify(update),
      Math.floor(Date.now() / 1000),
    ).run();
    return json({ ok: true, inserted: result.meta.changes });
  } catch {
    return json({ ok: false, error: "queue unavailable" }, 503);
  }
}

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    if (request.method === "POST" && path === "/tg-webhook") return webhook(request, env);
    if (request.method === "GET" && path === "/health") return json({ ok: true });
    if (request.method === "GET" && path === "/peek") {
      try {
        const cutoff = Math.floor(Date.now() / 1000) - LEASE_SECS;
        const row = await env.DB.prepare(PEEK_SQL).bind(cutoff).first();
        return json({
          ok: true,
          pending: row.pending,
          ready: row.ready,
          stale_processing: row.stale_processing,
        });
      } catch {
        return json({ ok: false, error: "queue unavailable" }, 503);
      }
    }
    return json({ ok: false, error: "not found" }, 404);
  },
};
