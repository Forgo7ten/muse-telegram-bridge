# 多 bot 协作：派活与汇报

目标场景：你在群里对 bot1 说「@bot1，让 @bot2 和 @bot3 把 XX 做一下」，bot1 派活，bot2/bot3 干活并汇报，bot1 汇总后向你汇报。所有 bot 都接在同一个 VPS 网关上（可以属于同一台 Muse，也可以分属多台 Muse）。

## 分工原则：网关只转发，agent 做仲裁

网关不解析“谁先被 @”这类格式细节。它只做两件确定的事：白名单把关（非白名单发送者直接丢弃），以及把冲着本 bot 的消息转发入队（@本 bot、回复本 bot、发给本 bot 的命令）。

“谁来主办”由 agent 在总线上抢占决定：几个 bot 都收到同一条多 bot 消息时，各自的 agent 先判断语义上自己是不是被指派的执行者，是则运行 `bus.py claim-orchestration` 原子抢占（网关 `bot_claims` 表，`INSERT OR IGNORE`）。抢到的 bot 是 primary，负责行动和派活；没抢到的 bot 静默标记完成，等派活。这样「@bot2，让 bot1 做 X」这种语义优先于 @ 顺序的情况也能正确分工，网关里没有任何格式规则需要维护。

因为所有 bot 共用同一个网关数据库，抢占天然跨 Muse 生效（`shared: true`），不需要额外的共享总线配置。

## 两种拓扑都支持

- **一个 Muse 跑多个 bot**：同一个 agent 兼任所有 bot（一个 client 多个 bot，每 bot 一份 config + 一个 hook），派活后它用子 agent 分工执行，再分别以各 bot 身份发消息。
- **Muse 与 bot 一一对应**（多个 Muse 协作）：每个 Muse 一个 client、自己的 bot 与 token，彼此通过群里的 bot-to-bot 消息 + 任务总线派活汇报。注意信任边界：网关运营者能看到所有排队消息并持有所有 bot token，只加入你信任的网关（见 [vps.md](vps.md#security-boundaries-and-trust-model)）。

## 两条轨道

- **群消息（运输层）**：派活和汇报都发在群里，你能直接看到全过程。消息经网关入队，bot 当时不在线也不会丢。需要开启 Telegram 的 Bot-to-Bot Communication Mode，bot 之间才能在群里互相收到 `/task@…`、`/report@…` 这类定向消息。
- **任务总线（记账层）**：网关 `bot_tasks` 表记录每件派出的活：派给谁、内容、状态、结果。bot1 靠它汇总汇报、发现卡住的任务；bot-to-bot 没开或消息没送达时，hook 还会靠 `/peek` 里合并返回的总线计数唤醒 bot 领取任务，总线单独也能跑通全流程。派活的 `to_bot` 必须是网关已配置的 bot，打错 id 会直接报错，不会静默堆积。每件任务都记录 `origin_user_id`/`origin_role`（最初下指令的人及其在派活 bot 处的等级），执行方按这个等级处理、不越级；网关配置 `bus_cross_client: false` 时禁止跨 client 派活（同 client 内仍可）。

完整流程：

```
你 ──@bot1 让 bot2/bot3 做 X──▶ 三个 bot 的队列都收到定向副本
bot1 agent 抢占主办 ──bus.py create──▶ bot_tasks ×2
bot1 ──群里──▶ 「已派给 bot2、bot3」+ /task@bot2 #1 …、/task@bot3 #2 …
bot2/bot3 收到派活 ──bus.py claim-task──▶ 干活 ──群里发进展与成果
bot2/bot3 ──/report@bot1 #1 done + bus.py complete──▶ bot1
bot1 读总线结果 ──汇总汇报──▶ 你（ack-report 标记已汇报）
```

安全边界：

- 网关只转发白名单内的消息：人类发送者要 owner/member 角色，bot 发送者要 `bot` 角色（网关配置 `partner_bot_ids` 种子，或聊天里 `/allow @bot` 加入）；非白名单一律不转发。白名单 bot 的消息也必须冲着本 bot（命令或回复），闲聊不入队。
- bot 发来的消息只认 `/task@…` 和 `/report@…` 两种可执行形式；bot 之间不自由聊天，避免互相触发死循环。
- 任务继承原始发送者的信任等级（落账为 `origin_user_id`/`origin_role`）：你派的活按主人权限，成员派的活保持成员范围；执行方不会因为“是 bot1 说的”就越级。跨 client 时尤其注意：派活方的主人不等于执行方的主人，除非 `origin_user_id` 在执行方也是主人，否则不得给主人级权限。网关运营者能看到所有排队消息与总线任务明文，只加入信任的网关。

## 配置清单

1. 每个 bot 开启 Bot-to-Bot Communication Mode：`python3 tools/tg.py set-bot-to-bot`（或 BotFather 里手动开）。
2. 把伙伴 bot 加进白名单（bot 和人共用同一张白名单表，bot 的角色是 `bot`）。两种方式任选：
   - 聊天里快速加：主人对 bot1 发 `/allow @bot2的username`，或回复 bot2 的一条消息发 `/allow`；agent 会解析出数字 id 并以 `bot` 角色入表。注意是**互相**加白：bot1 加 bot2（才能收到 bot2 的汇报），bot2 也要加 bot1（才能收到 bot1 的派活）。
   - 网关配置种子：每个 bot 的 `partner_bot_ids` 里写其他 bot 的 id。
3. primary bot 的 agent 可直接通过 `bus.py peers` 查询网关上所有可达协作 bot 的 `bot_id` 与 `username`（也可写在 Muse 侧配置 `partner_bot_ids` 中）。
4. 多 bot 群建议在网关配置里给每个 bot 开 `strict_commands`，避免裸 `/cmd` 让所有 bot 一起答；BotFather 的 Privacy Mode 保持开启即可。

## 常用命令

```bash
python3 tools/tg.py set-bot-to-bot
python3 tools/bus.py peers
python3 tools/bus.py claim-orchestration --chat-id <群id> --message-id <id> --bot-id <本bot id>
python3 tools/bus.py create --from-bot <bot1 id> --to-bot <bot2 id> --chat-id <群id> --reply-to <消息id> --origin-user-id <发送者id> --origin-role owner --task "…"
python3 tools/bus.py claim-task --task-id <id> --bot-id <bot2 id>
python3 tools/bus.py touch --task-id <id> --claim-token <t>
python3 tools/bus.py complete --task-id <id> --claim-token <t> --result "…"
python3 tools/bus.py list --bot-id <bot1 id> --as assigner --unreported
python3 tools/bus.py ack-report --task-id <id>
```
