// Offline HTTP route tests using separate in-memory D1 adapters.
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
import { test } from "node:test";

const source = readFileSync(new URL("./worker.js", import.meta.url));
const { default: worker } = await import("data:text/javascript;base64," + source.toString("base64"));

const OWNER = 11, MEMBER = 22, A = 1234, B = 2345, GROUP = -10010;

function setup(botId = B, username = "TargetBot", roles = [[OWNER, "owner"], [MEMBER, "member"], [A, "bot"]]) {
  const queue = new Map();
  const allow = new Map(roles);
  const DB = {
    prepare(sql) {
      return {
        bind(...params) {
          return {
            async first() {
              if (sql.startsWith("SELECT role FROM allowlist")) {
                const role = allow.get(params[0]);
                return role ? { role } : null;
              }
              if (sql.includes("FROM updates AS u")) {
                const [cutoff] = params;
                const all = [...queue.values()];
                const pending = all.filter((r) => r.status === "pending");
                const stale = all.filter((r) => r.status === "processing" && r.claimed_at < cutoff);
                const ready = [...pending, ...stale].filter((r) => !all.some((a) =>
                  a.chat_id === r.chat_id && a.status === "processing" && a.claimed_at >= cutoff));
                return { pending: pending.length, ready: ready.length, stale_processing: stale.length };
              }
              throw new Error("unexpected SQL " + sql);
            },
            async run() {
              assert.match(sql, /INSERT OR IGNORE INTO updates/);
              const [update_id, chat_id, chat_type, user_id, kind, sender_role, payload] = params;
              if (queue.has(update_id)) return { meta: { changes: 0 } };
              queue.set(update_id, { update_id, chat_id, chat_type, user_id, kind, sender_role, payload: JSON.parse(payload), status: "pending" });
              return { meta: { changes: 1 } };
            },
          };
        },
      };
    },
  };
  return { queue, allow, env: { DB, WEBHOOK_SECRET: "offline-fixture", BOT_ID: String(botId),
    BOT_USERNAME: username, PARTNER_CHAT_IDS: String(GROUP), STRICT_COMMANDS: "1" } };
}

let seq = 40;
function make({ text = "hello", id = OWNER, isBot = false, chat = GROUP, type = "supergroup",
  entities = [], override = {} } = {}) {
  return { update_id: ++seq, message: { message_id: seq + 100, text,
    from: { id, is_bot: isBot }, chat: { id: chat, type }, entities, ...override } };
}
function request(update, secret = "offline-fixture", extra = {}) {
  return new Request("https://offline.invalid/tg-webhook", { method: "POST",
    headers: { "x-telegram-bot-api-secret-token": secret, ...extra },
    body: typeof update === "string" ? update : JSON.stringify(update) });
}
async function post(env, update) { return (await worker.fetch(request(update), env)).json(); }
const botTask = (text = "/task@TargetBot Summarize public notes", changes = {}) =>
  make({ id: A, isBot: true, text, ...changes });

test("separate bridges receive only their own complete dispatch; no shared D1", async () => {
  const a = setup(A, "SourceBot", [[A, "bot"]]);
  const b = setup();
  const update = botTask("/task@TargetBot Review the public notes.\nReturn three bullets.");
  // The same group traffic can reach both Workers; deterministic destination
  // checks, not a shared claim, select the recipient.
  assert.equal((await post(a.env, update)).inserted, 0);
  assert.equal((await post(b.env, update)).inserted, 1);
  assert.equal(a.queue.size, 0);
  const row = b.queue.get(update.update_id);
  assert.equal(row.user_id, A);
  assert.equal(row.chat_id, GROUP);
  assert.equal(row.payload.message.text, update.message.text);
  assert.deepEqual([row.kind, row.sender_role], ["partner_task", "bot"]);
  assert.equal((await post(b.env, update)).inserted, 0, "Telegram retry gets deduped");
  assert.equal((await post(b.env, botTask(update.message.text))).inserted, 1,
    "a new Telegram message is a new conversation");
});

test("partner task is exact; edits, forwards, replies, wrong group and DM stay out", async () => {
  const b = setup();
  const invalid = [
    botTask("/task@TargetBot2 similar username"),
    botTask("/task something"),
    botTask("/task@TargetBot \n\t"),
    botTask("Progress: @TargetBot"),
    botTask("/report@TargetBot done"),
    botTask("Here is the result", { override: { reply_to_message: { from: { id: B, is_bot: true } } } }),
    botTask("/task@TargetBot quoted result", { override: { reply_to_message: { from: { id: B, is_bot: true } } } }),
    botTask("/task@TargetBot private", { chat: A, type: "private" }),
    botTask("/task@TargetBot other group", { chat: -2000 }),
    botTask("/task@TargetBot unlisted sender", { id: MEMBER }),
    botTask("/task@TargetBot forwarded", { override: { forward_origin: { type: "user" } } }),
  ];
  const edited = botTask();
  invalid.push({ update_id: edited.update_id, edited_message: edited.message });
  for (const update of invalid) assert.equal((await post(b.env, update)).inserted, 0);
  assert.equal(b.queue.size, 0);
  assert.equal((await post(b.env, botTask("/task@TARGETBOT complete text"))).inserted, 1);
  b.allow.delete(A);
  assert.equal((await post(b.env, botTask())).inserted, 0, "role revocation applies to next webhook");
  const emptyChatList = { ...b.env, PARTNER_CHAT_IDS: "" };
  b.allow.set(A, "bot");
  assert.equal((await post(emptyChatList, botTask())).inserted, 0);
});

test("human owner/member roles and exact command/mention routing remain independent", async () => {
  const { env, queue } = setup();
  for (const id of [OWNER, MEMBER]) {
    assert.equal((await post(env, make({ id, chat: id, type: "private" }))).inserted, 1);
  }
  const strictBare = make({ text: "/help", entities: [{ type: "bot_command", offset: 0, length: 5 }] });
  assert.equal((await post(env, strictBare)).inserted, 0);
  assert.equal((await post({ ...env, STRICT_COMMANDS: "0" }, strictBare)).inserted, 1);
  const addressed = "/ask@TargetBot";
  const update = make({ text: addressed + " ask @SourceBot about X", entities: [
    { type: "bot_command", offset: 0, length: addressed.length },
  ] });
  assert.equal((await post(env, update)).inserted, 1);
  assert.equal((await post({ ...env, BOT_USERNAME: "SourceBot" }, make({
    text: update.message.text, entities: update.message.entities,
    override: { reply_to_message: { from: { id: B } } },
  }))).inserted, 0, "explicit command takes precedence over the reply destination");
  const longMention = "@TargetBot2";
  assert.equal((await post(env, make({
    text: longMention, entities: [{ type: "mention", offset: 0, length: longMention.length }],
  }))).inserted, 0);
  const exactMention = "🙂 @TargetBot";
  assert.equal((await post(env, make({
    text: exactMention, entities: [{ type: "mention", offset: 3, length: "@TargetBot".length }],
  }))).inserted, 1, "Telegram UTF-16 offsets match JS offsets");
  assert.equal((await post(env, make({ override: { reply_to_message: { from: { id: B } } } }))).inserted, 1);
  assert.equal((await post(env, make({ id: 333, chat: 333, type: "private" }))).inserted, 0);
  assert.equal((await post(env, make({ chat: OWNER, type: "private", override: { sender_chat: { id: -2 } } }))).inserted, 0);
  assert.equal(queue.size, 6);
});

test("webhook secret, malformed input, callback authorization and D1 retry status", async () => {
  const { env, queue } = setup();
  assert.equal((await worker.fetch(request(make(), "wrong"), env)).status, 401);
  assert.equal((await worker.fetch(request("bad-json"), env)).status, 400);
  assert.equal((await worker.fetch(request({}), env)).status, 400);
  assert.equal((await worker.fetch(request(make(), "offline-fixture", { "content-length": "1000001" }), env)).status, 413);
  for (const id of [MEMBER, OWNER]) {
    const update = { update_id: ++seq, callback_query: { id: "click",
      from: { id, is_bot: false }, message: { chat: { id: OWNER, type: "private" }, from: { id: B, is_bot: true } } } };
    assert.equal((await post(env, update)).inserted, Number(id === OWNER));
  }
  assert.equal(queue.size, 1);
  const failed = { ...env, DB: { prepare() { throw Error("offline D1 fixture"); } } };
  assert.equal((await worker.fetch(request(make({ chat: OWNER, type: "private" })), failed)).status, 503);
  assert.equal((await worker.fetch(new Request("https://offline.invalid/peek"), failed)).status, 503);
  assert.equal((await worker.fetch(new Request("https://offline.invalid/missing"), env)).status, 404);
  assert.equal((await worker.fetch(new Request("https://offline.invalid/health"), env)).status, 200);
});

test("auth and scheduling metadata cannot be overridden by the incoming object; no outbound ACK", async () => {
  const { env, queue } = setup();
  const fetchBefore = globalThis.fetch;
  let outgoing = 0;
  try {
    globalThis.fetch = () => { outgoing++; throw Error("webhook should not call out"); };
    const update = { ...botTask(), kind: "human", sender_role: "owner" };
    assert.equal((await post(env, update)).inserted, 1);
    assert.equal(queue.get(update.update_id).sender_role, "bot");
    assert.equal(outgoing, 0);
  } finally {
    globalThis.fetch = fetchBefore;
  }
});
