# 底层原理：消息如何从 Telegram 到达 Muse

## 一句话

Telegram 不直接连 Muse 的虚拟机。消息先落到 Cloudflare 的持久队列里，Muse 运行时托管的 hook 在虚拟机之外轮询队列，有新消息就唤醒一个 agent 回合来领取处理。**连接方向永远是 Muse 主动拉取，桥不主动连 Muse。**

## 全链路

```
你发消息
  │
  ▼
Telegram 服务器 ──POST /tg-webhook（带 secret 头）──▶ Cloudflare Worker
                                                        │ 校验 secret、过滤
                                                        │ （主人私聊 / 群内定向消息）
                                                        ▼
                                                   D1 队列（pending）
                                                        │
   Muse hook（运行时托管，虚拟机之外）每 5 秒 GET /peek ─┘
        │ 有新消息 → wake
        ▼
   agent 回合启动（需要时运行时拉起虚拟机）
        │ queue.py claim（领取令牌 + 10 分钟租约）
        │ tg.py：输入中 → 进度编辑 → 流式呈现答案
        ▼
   queue.py done（校验领取令牌）→ 消息完成
```

## 三个关键设计

### 1. 收与处理分离，中间隔一个持久队列

Worker 只做收件：校验 `X-Telegram-Bot-Api-Secret-Token`、按规则过滤（陌生人私聊直接丢弃；群里只收 @bot、回复 bot、发给本 bot 的命令）、把原始 update JSON 写进 D1（`update_id` 做主键，Telegram 重试投递自动去重），然后立刻返回。Worker 和 D1 在 Cloudflare 上永不休眠，与 Muse 虚拟机的生死无关。

### 2. hook 在虚拟机之外轮询

Muse 的 hook 由运行时托管运行，不依附于某台虚拟机的进程生命周期。它每 5 秒请求 Worker 的 `/peek`（只返回待处理计数，不返回内容——因为 hook 探测器运行时拿不到连接器凭据，所以这个接口按设计公开但只报计数）。发现新消息就 `wake`：运行时启动一个 agent 回合（需要时拉起虚拟机），并把 `hook/hook-prompt.md` 作为这个回合的常驻指令。15 秒唤醒冷却把突发消息攒批，避免每 5 秒开一个新回合。

### 3. 领取语义防重复、防丢失

agent 用 `queue.py claim` 领取消息：一条原子 UPDATE 给一批行盖上随机领取令牌和时间戳，两个回合不可能领到同一行。处理中用 `touch` 心跳续租（租约 10 分钟）；`done`/`fail` 必须带对令牌且校验实际更新行数，租约被抢走时明确报 `claim_lost`，不会静默重复回复。失败的消息回到 pending 重试，3 次后标记 failed。

回复走 Telegram Bot API（`tg.py`）：先发“输入中”状态，再反复编辑同一条状态消息呈现工具进度和渐进答案（模拟流式），长文自动按 4096 字切分，遇到 429 按 `retry_after` 重试。bot token 与 Cloudflare token 都只存在 Muse 保险库，请求时由代理换入，脚本和文件里没有明文。

## 虚拟机关闭/被替换时会怎样

| 场景 | 影响 |
|---|---|
| 虚拟机空闲时被替换 | 无影响。hook 注册、配置文件、脚本都在持久化的 home 目录与运行时里，新虚拟机直接接手 |
| 消息到达时虚拟机不存在 | 无影响。Worker 照常收件入队（设了 `BOT_TOKEN` secret 时即时确认也照发），hook 唤醒时运行时拉起虚拟机处理 |
| 处理中途虚拟机被杀 | 当前回合中断；该消息的租约 10 分钟后过期，自动回到可领取状态，下个回合重新处理。唯一残余风险：回复已发出、done 还没写时崩溃，可能重复一条（at-least-once 语义，窗口很小） |
| Muse 服务整体不可用 | 消息在 D1 里排队等待，不丢；服务恢复后 hook 唤醒、积压按顺序排空 |
| Cloudflare 不可用 | Telegram 投递失败会按其策略重试；Worker 恢复后继续。这一段是 Cloudflare 的可用性，与 Muse 无关 |

一句话总结：**虚拟机只是“处理消息的临时工位”，不是“收消息的门面”**。门面（Worker + D1）和门铃（hook）都在虚拟机之外，所以虚拟机关闭最多让回复晚几秒到几分钟，不会丢消息，也不会让 bot 失联。
