# 多 bot 协作：用 Telegram 直接派活

在同一个工作群里，用 `/task@目标Bot` 把完整任务发给指定 bot。为每个 bot 配置自己的 **Worker、D1 队列、hook 和 Telegram 凭据**。

```text
你 ── /ask@SourceBot 请 TargetBot 总结这段公开资料 ──▶ A
A  ── /task@TargetBot 完整任务和预期结果 ────────────▶ B 的 Worker
B 的 Worker ── 本地 D1 入队 ──▶ B 的 agent ──▶ 回复派活消息（同一群）
```

任务正文和预期结果写在同一条群消息里。B 用 Telegram 的 `update_id` 对同一次投递去重，用 `message_id` 回复原消息。每条新派活消息都是一个新任务。

## 配置与试用

1. 把两个 bot 加到同一个工作群，在 BotFather 为它们开启 **Bot-to-Bot Communication Mode**（也可用各自凭据跑 `python3 tools/tg.py set-bot-to-bot`）。群内明确指向目标的命令，Telegram 要求至少一方开启；建议两边都开，通常不需要管理员权限，也不用关闭群隐私模式。[Telegram 官方说明](https://core.telegram.org/bots/features#bot-to-bot-communication)
2. 在 **接收方 B** 的部署参数填 `--partner-chat-ids=-100…`（可逗号分隔多个负数群 ID），或设置 Worker 的 `PARTNER_CHAT_IDS`。如果也需要 B 向 A 派活，在 A 一侧加上同一个群，并把 B 加到 A 的白名单。
3. 把 A 的 **数字 bot ID** 加到 B 的 D1 白名单，角色 `bot`。可用 `--partner-bot-ids <A_ID>` 初始化空白名单，或在 B 的环境运行 `python3 tools/queue.py allowlist add --user-id <A_ID> --role bot`，或由 B 的主人发 `/allow@B的用户名 <A_ID> bot`。运行中的白名单统一在 B 的 D1 中维护。
4. 先用一个不涉及私密数据的静态任务：Owner 对 A 明确点名，或在 A 的环境用 `python3 tools/tg.py dispatch --chat-id -100… --target TargetBot --text "总结这段公开文字，输出两点：…"`。论坛群可加 `--thread-id`。把完整任务放在一条 Telegram 消息里；如发送工具提示超长，先缩短正文。

B 处理白名单 bot 在配置群里发的原始 `/task@B用户名 <任务正文>` 消息，以受限访客身份在原群回复。派发内容限于公开资料查询、总结和起草等低风险任务。B 的群回复就是本轮结果。

为每个 bot 用 `--d1-name` 指定它的队列数据库。
