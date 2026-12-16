// Local tests for worker.js with an in-memory fake D1. Run: node worker/test.mjs
import worker from "./worker.js";

const OWNER_ID = 1111111111;
const STRANGER_ID = 2222222222;
const BOT_ID = 999000111;

const rows = new Map();
const allowRows = [{ user_id: 3333333333, role: "member" }, { user_id: 777000333, role: "bot" }];
const busRows = [
  { id: 1, from_bot: 555000111, to_bot: BOT_ID, status: "pending", claimed_at: null, reported_at: null },
  { id: 2, from_bot: BOT_ID, to_bot: 555000111, status: "done", claimed_at: null, reported_at: null },
  { id: 3, from_bot: BOT_ID, to_bot: 555000111, status: "done", claimed_at: null, reported_at: 123 },
];
function stmt(sql) {
  return {
    _args: [],
    bind(...args) { this._args = args; return this; },
    async run() {
      if (sql.startsWith("INSERT OR IGNORE")) {
        const [id, chatId, chatType, userId, payload, ts] = this._args;
        if (rows.has(id)) return { meta: { changes: 0 } };
        rows.set(id, { update_id: id, chat_id: chatId, chat_type: chatType, user_id: userId, payload, status: "pending", received_at: ts, claimed_at: null });
        return { meta: { changes: 1 } };
      }
      if (sql.startsWith("UPDATE updates SET ack_message_id")) {
        const [ackId, id] = this._args;
        if (rows.has(id)) rows.get(id).ack_message_id = ackId;
        return { meta: { changes: 1 } };
      }
      throw new Error("unexpected run sql: " + sql);
    },
    async all() {
      if (sql.includes("FROM allowlist")) return { results: allowRows };
      throw new Error("unexpected all sql: " + sql);
    },
    async first() {
      if (sql.includes("FROM bot_tasks")) {
        const [toBot, , staleBefore, fromBot] = this._args;
        return {
          pending_tasks: busRows.filter((r) => r.to_bot === toBot && r.status === "pending").length,
          stale_tasks: busRows.filter((r) => r.to_bot === toBot && r.status === "processing" && r.claimed_at < staleBefore).length,
          done_unreported: busRows.filter((r) => r.from_bot === fromBot && r.status === "done" && !r.reported_at).length,
          max_task_id: Math.max(0, ...busRows.filter((r) => r.to_bot === toBot && r.status === "pending").map((r) => r.id)),
        };
      }
      if (sql.includes("FROM updates WHERE status IN")) {
        const [staleBefore] = this._args;
        const all = [...rows.values()];
        const p = all.filter((r) => r.status === "pending");
        const pcc = [];
        const stale = all.filter((r) => r.status === "processing" && r.claimed_at < staleBefore);
        return {
          pending: p.length,
          pending_cc: pcc.length,
          stale_processing: stale.length,
          max_update_id: p.length ? Math.max(...p.map((r) => r.update_id)) : null,
          oldest_received_at: p.length ? Math.min(...p.map((r) => r.received_at)) : null,
        };
      }
      throw new Error("unexpected first sql: " + sql);
    },
  };
}

const baseEnv = {
  DB: { prepare: stmt },
  WEBHOOK_SECRET: "test-secret",
  OWNER_IDS: String(OWNER_ID),
  BOT_USERNAME: "walker_bot",
  BOT_ID: String(BOT_ID),
  PARTNER_BOT_IDS: "555000111",
};

let failures = 0;
function check(name, cond) { console.log((cond ? "PASS " : "FAIL ") + name); if (!cond) failures++; }
function post(body, secret = "test-secret") {
  return new Request("https://x/tg-webhook", {
    method: "POST",
    headers: { "x-telegram-bot-api-secret-token": secret, "content-type": "application/json" },
    body: typeof body === "string" ? body : JSON.stringify(body),
  });
}

const ownerMsg = { update_id: 42, message: { message_id: 7, chat: { id: OWNER_ID, type: "private" }, from: { id: OWNER_ID, is_bot: false }, text: "hi" } };

// 1. wrong secret -> 401
let r = await worker.fetch(post(ownerMsg, "nope"), baseEnv);
check("wrong secret 401", r.status === 401);

// 2. insert ok + fields extracted
r = await worker.fetch(post(ownerMsg), baseEnv);
let b = await r.json();
check("insert ok", r.status === 200 && b.inserted === 1);
check("fields extracted", rows.get(42).chat_id === OWNER_ID && rows.get(42).user_id === OWNER_ID && rows.get(42).chat_type === "private");

// 3. duplicate deduped
r = await worker.fetch(post(ownerMsg), baseEnv);
b = await r.json();
check("duplicate deduped", b.inserted === 0 && rows.size === 1);

// 4. peek counts
r = await worker.fetch(new Request("https://x/peek"), baseEnv);
b = await r.json();
check("peek counts", b.pending === 1 && b.max_update_id === 42 && b.stale_processing === 0);

// 5. bad json / 404 / health
r = await worker.fetch(post("not json"), baseEnv);
check("bad json 400", r.status === 400);
r = await worker.fetch(new Request("https://x/nope"), baseEnv);
check("404", r.status === 404);
r = await worker.fetch(new Request("https://x/health"), baseEnv);
check("health", (await r.json()).ok === true);

// 6. instant ack: owner private -> ack; stranger private -> no ack; group mention -> ack; group plain -> no ack
const tgCalls = [];
const realFetch = globalThis.fetch;
globalThis.fetch = async (u) => {
  tgCalls.push(String(u));
  if (String(u).endsWith("/sendMessage")) return { json: async () => ({ ok: true, result: { message_id: 99 } }) };
  return { json: async () => ({ ok: true, result: true }) };
};
const ackEnv = { ...baseEnv, BOT_TOKEN: "fake-token" };

const ownerMsg2 = { update_id: 43, message: { message_id: 8, chat: { id: OWNER_ID, type: "private" }, from: { id: OWNER_ID, is_bot: false }, text: "hello" } };
r = await worker.fetch(post(ownerMsg2), ackEnv);
check("owner ack sent", tgCalls.length === 2 && rows.get(43).ack_message_id === 99);

tgCalls.length = 0;
const strangerMsg = { update_id: 44, message: { message_id: 9, chat: { id: STRANGER_ID, type: "private" }, from: { id: STRANGER_ID, is_bot: false }, text: "spam" } };
r = await worker.fetch(post(strangerMsg), ackEnv);
check("stranger gets no ack", tgCalls.length === 0);

const groupMention = { update_id: 45, message: { message_id: 10, chat: { id: -1001, type: "supergroup" }, from: { id: STRANGER_ID, is_bot: false }, text: "@walker_bot 你好", entities: [{ type: "mention", offset: 0, length: 11 }] } };
r = await worker.fetch(post(groupMention), ackEnv);
b = await r.json();
check("stranger group mention dropped", tgCalls.length === 0 && b.skipped === "not_whitelisted" && !rows.has(45));

tgCalls.length = 0;
const groupPlain = { update_id: 46, message: { message_id: 11, chat: { id: -1001, type: "supergroup" }, from: { id: STRANGER_ID, is_bot: false }, text: "大家聊聊" } };
r = await worker.fetch(post(groupPlain), ackEnv);
check("group plain no ack", tgCalls.length === 0);

const groupReply = { update_id: 47, message: { message_id: 12, chat: { id: -1001, type: "supergroup" }, from: { id: STRANGER_ID, is_bot: false }, text: "追问一下", reply_to_message: { message_id: 99, from: { id: BOT_ID, is_bot: true, username: "walker_bot" } } } };
r = await worker.fetch(post(groupReply), ackEnv);
check("stranger group reply dropped", tgCalls.length === 0 && !rows.has(47));

// duplicate delivery -> no second ack
tgCalls.length = 0;
r = await worker.fetch(post(ownerMsg2), ackEnv);
check("duplicate sends no ack", tgCalls.length === 0);

// bare /command in group counts as directed at the bot
const groupCmd = { update_id: 48, message: { message_id: 13, chat: { id: -1001, type: "supergroup" }, from: { id: STRANGER_ID, is_bot: false }, text: "/help", entities: [{ type: "bot_command", offset: 0, length: 5 }] } };
r = await worker.fetch(post(groupCmd), ackEnv);
check("stranger bare command dropped", tgCalls.length === 0 && !rows.has(48));

// command addressed to another bot does not ack
tgCalls.length = 0;
const groupOtherCmd = { update_id: 49, message: { message_id: 14, chat: { id: -1001, type: "supergroup" }, from: { id: STRANGER_ID, is_bot: false }, text: "/help@other_bot", entities: [{ type: "bot_command", offset: 0, length: 15 }] } };
r = await worker.fetch(post(groupOtherCmd), ackEnv);
check("group other-bot command no ack", tgCalls.length === 0);
globalThis.fetch = realFetch;

// edited_message: user_id extracted from edited_message.from
const edit = { update_id: 50, edited_message: { message_id: 7, chat: { id: OWNER_ID, type: "private" }, from: { id: OWNER_ID, is_bot: false }, text: "hi (edited)" } };
r = await worker.fetch(post(edit), baseEnv);
b = await r.json();
check("edited_message user_id", b.inserted === 1 && rows.get(50).user_id === OWNER_ID);

// callback_query: user_id is the clicker, not the bot
const cb = { update_id: 51, callback_query: { id: "cb1", from: { id: OWNER_ID, is_bot: false }, message: { message_id: 99, chat: { id: OWNER_ID, type: "private" }, from: { id: BOT_ID, is_bot: true } }, data: "yes" } };
r = await worker.fetch(post(cb), baseEnv);
b = await r.json();
check("callback_query user_id", b.inserted === 1 && rows.get(51).user_id === OWNER_ID && rows.get(51).chat_id === OWNER_ID);

// admission control: strangers and non-directed group messages never enter the queue
r = await worker.fetch(post({ update_id: 60, message: { message_id: 20, chat: { id: STRANGER_ID, type: "private" }, from: { id: STRANGER_ID, is_bot: false }, text: "spam2" } }), baseEnv);
b = await r.json();
check("stranger private skipped", r.status === 200 && b.inserted === 0 && b.skipped === "not_whitelisted" && !rows.has(60));

r = await worker.fetch(post({ update_id: 61, message: { message_id: 21, chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false }, text: "闲聊" } }), baseEnv);
b = await r.json();
check("group non-directed skipped", b.skipped === "group_not_directed" && !rows.has(61));

r = await worker.fetch(post({ update_id: 62, message: { message_id: 22, chat: { id: -1002, type: "channel" }, from: { id: OWNER_ID, is_bot: false }, text: "post" } }), baseEnv);
b = await r.json();
check("channel skipped", b.skipped === "unsupported_chat_type" && !rows.has(62));

r = await worker.fetch(post({ update_id: 63, my_chat_member: { chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false } } }), baseEnv);
b = await r.json();
check("non-message update skipped", b.skipped === "non_message_update" && !rows.has(63));

// empty whitelist (no env ids, empty table) -> fail closed for everyone
const emptyDb = { prepare: (sql) => ({ bind() { return this; }, async all() { return { results: [] }; }, async run() { return { meta: { changes: 1 } }; }, async first() { return { pending: 0, stale_processing: 0, max_update_id: null, oldest_received_at: null }; } }) };
const noOwnerEnv = { ...baseEnv, OWNER_IDS: "", ALLOWED_IDS: "", PARTNER_BOT_IDS: "", DB: emptyDb };
r = await worker.fetch(post({ update_id: 64, message: { message_id: 23, chat: { id: STRANGER_ID, type: "private" }, from: { id: STRANGER_ID, is_bot: false }, text: "hi" } }), noOwnerEnv);
b = await r.json();
check("empty whitelist drops private", r.status === 200 && b.inserted === 0 && b.skipped === "whitelist_not_configured" && !rows.has(64));

r = await worker.fetch(post({ update_id: 65, message: { message_id: 24, chat: { id: OWNER_ID, type: "private" }, from: { id: OWNER_ID, is_bot: false }, text: "hi" } }), noOwnerEnv);
b = await r.json();
check("empty whitelist drops even would-be owner", b.skipped === "whitelist_not_configured" && !rows.has(65));

r = await worker.fetch(post({ update_id: 66, callback_query: { id: "cb2", from: { id: OWNER_ID, is_bot: false }, message: { message_id: 99, chat: { id: OWNER_ID, type: "private" }, from: { id: BOT_ID, is_bot: true } }, data: "yes" } }), noOwnerEnv);
b = await r.json();
check("empty whitelist drops callback", b.skipped === "whitelist_not_configured" && !rows.has(66));

// garbage OWNER_IDS: env yields no owners, but the D1 member still counts,
// so a non-member is dropped as not_whitelisted (not a config error)
const garbageOwnerEnv = { ...baseEnv, OWNER_IDS: "abc,0,-5" };
r = await worker.fetch(post({ update_id: 67, message: { message_id: 25, chat: { id: OWNER_ID, type: "private" }, from: { id: OWNER_ID, is_bot: false }, text: "hi" } }), garbageOwnerEnv);
b = await r.json();
check("garbage OWNER_IDS drops non-member", b.skipped === "not_whitelisted" && !rows.has(67));

// whitelist member (from D1 allowlist): private admitted, group mention admitted + acked
const MEMBER_ID = 3333333333;
tgCalls.length = 0;
r = await worker.fetch(post({ update_id: 70, message: { message_id: 30, chat: { id: MEMBER_ID, type: "private" }, from: { id: MEMBER_ID, is_bot: false }, text: "你好" } }), ackEnv);
b = await r.json();
check("member private admitted", b.inserted === 1 && rows.has(70));

tgCalls.length = 0;
r = await worker.fetch(post({ update_id: 71, message: { message_id: 31, chat: { id: -1001, type: "supergroup" }, from: { id: MEMBER_ID, is_bot: false }, text: "@walker_bot 在吗", entities: [{ type: "mention", offset: 0, length: 11 }] } }), ackEnv);
b = await r.json();
check("member group mention admitted", b.inserted === 1 && rows.has(71));

// member callback is dropped (buttons are owner-only)
r = await worker.fetch(post({ update_id: 72, callback_query: { id: "cb3", from: { id: MEMBER_ID, is_bot: false }, message: { message_id: 99, chat: { id: MEMBER_ID, type: "private" }, from: { id: BOT_ID, is_bot: true } }, data: "yes" } }), baseEnv);
b = await r.json();
check("member callback dropped", b.skipped === "non_owner_callback" && !rows.has(72));

// STRICT_COMMANDS: bare /cmd ignored, /cmd@thisbot admitted
const strictEnv = { ...ackEnv, STRICT_COMMANDS: "1" };
tgCalls.length = 0;
r = await worker.fetch(post({ update_id: 73, message: { message_id: 33, chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false }, text: "/help", entities: [{ type: "bot_command", offset: 0, length: 5 }] } }), strictEnv);
b = await r.json();
check("strict bare command skipped", b.skipped === "group_not_directed" && !rows.has(73));
r = await worker.fetch(post({ update_id: 74, message: { message_id: 34, chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false }, text: "/help@walker_bot", entities: [{ type: "bot_command", offset: 0, length: 16 }] } }), strictEnv);
b = await r.json();
check("strict addressed command admitted", b.inserted === 1 && rows.has(74));

// multi-bot mentions: the Worker forwards every directed copy;
// arbitration (who acts) happens agent-side via the bus claim.
r = await worker.fetch(post({ update_id: 80, message: { message_id: 40, chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false }, text: "@walker_bot 让 @other_bot 把报表做了", entities: [{ type: "mention", offset: 0, length: 11 }, { type: "mention", offset: 15, length: 10 }] } }), baseEnv);
b = await r.json();
check("multi-mention forwarded (this bot first)", b.inserted === 1 && rows.has(80));

r = await worker.fetch(post({ update_id: 81, message: { message_id: 41, chat: { id: -1001, type: "supergroup" }, from: { id: OWNER_ID, is_bot: false }, text: "@other_bot 让 @walker_bot 把报表做了", entities: [{ type: "mention", offset: 0, length: 10 }, { type: "mention", offset: 14, length: 11 }] } }), baseEnv);
b = await r.json();
check("multi-mention forwarded (this bot later)", b.inserted === 1 && rows.has(81));

// bus-peek counts for this bot
r = await worker.fetch(new Request("https://x/bus-peek"), baseEnv);
b = await r.json();
check("bus-peek counts", b.pending_tasks === 1 && b.done_unreported === 1 && b.max_task_id === 1 && b.stale_tasks === 0);

// bot-to-bot: partner bot dispatch via /task@thisbot is admitted
const PARTNER_BOT_ID = 555000111;
r = await worker.fetch(post({ update_id: 82, message: { message_id: 42, chat: { id: -1001, type: "supergroup" }, from: { id: PARTNER_BOT_ID, is_bot: true, username: "partner_bot" }, text: "/task@walker_bot #1 做报表", entities: [{ type: "bot_command", offset: 0, length: 16 }] } }), baseEnv);
b = await r.json();
check("partner bot dispatch admitted", b.inserted === 1 && rows.get(82).user_id === PARTNER_BOT_ID);

// partner bot plain group message (not directed) is dropped
r = await worker.fetch(post({ update_id: 83, message: { message_id: 43, chat: { id: -1001, type: "supergroup" }, from: { id: PARTNER_BOT_ID, is_bot: true, username: "partner_bot" }, text: "大家好" } }), baseEnv);
b = await r.json();
check("partner bot non-directed dropped", b.skipped === "bot_not_directed" && !rows.has(83));

// unknown bot is dropped even when directed
r = await worker.fetch(post({ update_id: 84, message: { message_id: 44, chat: { id: -1001, type: "supergroup" }, from: { id: 666000222, is_bot: true, username: "stranger_bot" }, text: "/task@walker_bot hi", entities: [{ type: "bot_command", offset: 0, length: 16 }] } }), baseEnv);
b = await r.json();
check("unknown bot dropped", b.skipped === "bot_not_whitelisted" && !rows.has(84));

// partner bot private message admitted (bot-to-bot private chat)
r = await worker.fetch(post({ update_id: 85, message: { message_id: 45, chat: { id: PARTNER_BOT_ID, type: "private" }, from: { id: PARTNER_BOT_ID, is_bot: true, username: "partner_bot" }, text: "task result ready" } }), baseEnv);
b = await r.json();
check("partner bot private admitted", b.inserted === 1 && rows.has(85));

// bot whitelisted via the allowlist table (role 'bot', e.g. added with /allow @bot)
r = await worker.fetch(post({ update_id: 86, message: { message_id: 46, chat: { id: -1001, type: "supergroup" }, from: { id: 777000333, is_bot: true, username: "table_bot" }, text: "/report@walker_bot #1 done", entities: [{ type: "bot_command", offset: 0, length: 18 }] } }), baseEnv);
b = await r.json();
check("table-whitelisted bot admitted", b.inserted === 1 && rows.has(86));

// a bot with only 'member' role is not a partner bot
r = await worker.fetch(post({ update_id: 87, message: { message_id: 47, chat: { id: -1001, type: "supergroup" }, from: { id: 3333333333, is_bot: true, username: "member_bot" }, text: "/task@walker_bot hi", entities: [{ type: "bot_command", offset: 0, length: 16 }] } }), baseEnv);
b = await r.json();
check("member-role bot sender dropped", b.skipped === "bot_not_whitelisted" && !rows.has(87));

// oversized payload -> 413
r = await worker.fetch(new Request("https://x/tg-webhook", { method: "POST", headers: { "x-telegram-bot-api-secret-token": "test-secret", "content-length": "2000000" }, body: "{}" }), baseEnv);
check("oversized 413", r.status === 413);

console.log(failures ? `\n${failures} FAILURE(S)` : "\nALL PASS");
process.exit(failures ? 1 : 0);
