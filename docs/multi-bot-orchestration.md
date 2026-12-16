# 多 bot 协作：派活与汇报

目标场景：你在群里对 bot1 说「@bot1，让 @bot2 和 @bot3 把 XX 做一下」，bot1 派活，bot2/bot3 干活并汇报，bot1 汇总后向你汇报。

## 分工原则：Worker 只转发，agent 做仲裁

Worker 不解析“谁先被 @”这类格式细节。它只做两件确定的事：白名单把关（非白名单人类发送者直接丢弃），以及把冲着本 bot 的消息转发入队（@本 bot、回复本 bot、发给本 bot 的命令）。

“谁来主办”由 agent 在总线上抢占决定：几个 bot 都收到同一条多 bot 消息时，各自的 agent 先判断语义上自己是不是被指派的执行者，是则运行 `bus.py claim-orchestration` 原子抢占（`bot_claims` 表，`INSERT OR IGNORE`）。抢到的 bot 是 primary，负责行动和派活；没抢到的 bot 静默标记完成，等派活。这样「@bot2，让 bot1 做 X」这种语义优先于 @ 顺序的情况也能正确分工，Worker 里没有任何格式规则需要维护。

## 两种拓扑都支持

- **一个 Muse 跑多个 bot**（多桥）：同一个 agent 兼任所有 bot，仲裁抢占在它自己的总线表里完成，派活后它用子 agent 分工执行，再分别以各 bot 身份发消息。
- **Muse 与 bot 一一对应**（多个 Muse 协作）：每个 Muse 只跑自己的 bot（自己的 Worker + 队列 D1 + hook），彼此通过群里的 bot-to-bot 消息派活汇报。仲裁抢占要跨 Muse 生效，前提是所有桥共享同一个总线 D1（部署时同一个 `--bus-d1-name`，即同一个 Cloudflare 账号，或由一方托管总线并给其他方 scoped API 权限）：抢占写的是同一张 `bot_claims` 表，谁先写谁主办，其他 Muse 的 agent 读到 `primary:false` 就退出。
- **没有共享总线时**（各 Muse 在不同 Cloudflare 账号、互不共享数据库）：抢占只能在本桥内留痕，`bus.py claim-orchestration` 会返回 `shared:false`。这时靠语义自选：每个 agent 只在自己明确是被指派的执行者时行动；语义实在分不清时，以文本中先被点名的 bot 为主办，其余 bot 等 `/task@…` 派活。派活本身是明确信号（只有收到 `/task@自己` 才干活），所以无共享总线时主要风险是两个 bot 同时自认主办，约定好上面的消歧规则即可避免。

## bot-to-bot 开关：可以用，而且应该开

Telegram 自 Bot API 10.0 起有 **Bot-to-Bot Communication Mode**：

- 群里：一个 bot 能收到另一个 bot 的消息，当消息是发给它的命令（如 `/task@TargetBot`）或对它消息的直接回复，且两个 bot 至少一方开启该模式。
- 私聊：双方都开启时，bot 可以用对方的 @username 私聊。
- 开启方式：BotFather 里打开，或运行 `python3 tools/tg.py set-bot-to-bot`（调用 `setMySettings` 的 `can_communicate_with_bots`）。

注意普通 @提及（非命令形式）不算 bot-to-bot 的投递条件，所以派活消息用 `/task@bot2` 这种命令形式，汇报用回复派活消息或 `/report@bot1`。

## 两条轨道：群消息运输 + 总线记账

- **群消息（运输层）**：派活和汇报都发在群里，你能直接看到全过程。消息经 webhook 进入各 bot 自己的 D1 队列，bot 当时不在线也不会丢。
- **任务总线（记账层）**：`bot_tasks` 表记录每件派出的活：派给谁、内容、状态、结果。bot1 靠它汇总汇报、发现卡住的任务；bot-to-bot 没开或消息没送达时，hook 还会靠 `/bus-peek` 的计数唤醒 bot 领取任务，总线单独也能跑通全流程。

完整流程：

```
你 ──@bot1 让 bot2/bot3 做 X──▶ 三个 bot 的 Worker 都转发入队
bot1 agent 抢占主办 ──bus.py create──▶ bot_tasks ×2
bot1 ──群里──▶ 「已派给 bot2、bot3」+ /task@bot2 #1 …、/task@bot3 #2 …
bot2/bot3 收到派活 ──bus.py claim-task──▶ 干活 ──群里发进展与成果
bot2/bot3 ──/report@bot1 #1 done + bus.py complete──▶ bot1
bot1 读总线结果 ──汇总汇报──▶ 你（ack-report 标记已汇报）
```

安全边界：

- Worker 只转发白名单内的消息：人类发送者要 owner/member 角色，bot 发送者要 `bot` 角色（同一张白名单表，`--partner-bot-ids` 种子或聊天里 `/allow @bot` 加入）；非白名单一律不转发。白名单 bot 的消息也必须冲着本 bot（命令或回复），闲聊不入队。
- bot 发来的消息只认 `/task@…` 和 `/report@…` 两种可执行形式；bot 之间不自由聊天，避免互相触发死循环。
- 任务继承原始发送者的信任等级：你派的活按主人权限，成员派的活保持成员范围；执行方不会因为“是 bot1 说的”就越级。

## 配置清单

1. 每个 bot 开启 Bot-to-Bot Communication Mode：`python3 tools/tg.py set-bot-to-bot`（或 BotFather 里手动开）。
2. 把伙伴 bot 加进白名单（bot 和人共用同一张白名单表，bot 的角色是 `bot`）。两种方式任选：
   - 聊天里快速加：主人对 bot1 发 `/allow @bot2的username`，或回复 bot2 的一条消息发 `/allow`；agent 会解析出数字 id 并以 `bot` 角色入表。注意是**互相**加白：bot1 加 bot2（才能收到 bot2 的汇报），bot2 也要加 bot1（才能收到 bot1 的派活）。
   - 部署时种子：`--partner-bot-ids <其他 bot 的 id，逗号分隔>`，deploy 会把它们以 `bot` 角色写入白名单表。
3. 共享总线：每个桥加同一个 `--bus-d1-name muse-bot-bus`（同一 Cloudflare 账号下）。
4. 把参与协作的 bot 的 id 与 username 告诉 primary bot 的 agent（写进配置或记忆），派活时要用。
5. 多 bot 群建议 `--strict-commands`，避免裸 `/cmd` 让所有 bot 一起答；BotFather 的 Privacy Mode 保持开启即可。

## 常用命令

```bash
python3 tools/tg.py set-bot-to-bot
python3 tools/bus.py claim-orchestration --chat-id <群id> --message-id <id> --bot-id <本bot id>
python3 tools/bus.py create --from-bot <bot1 id> --to-bot <bot2 id> --chat-id <群id> --task "…"
python3 tools/bus.py claim-task --task-id <id> --bot-id <bot2 id>
python3 tools/bus.py complete --task-id <id> --claim-token <t> --result "…"
python3 tools/bus.py list --bot-id <bot1 id> --as assigner
```
