# 底层原理：消息如何从 Telegram 到达 Muse

## 一句话

Telegram 不直接连 Muse 的虚拟机。消息先被 VPS 网关用 `getUpdates`
长轮询拉下来、落进 SQLite 持久队列，Muse 运行时托管的 hook 在
虚拟机之外轮询队列，有新消息就唤醒一个 agent 回合来领取处理。
**连接方向永远是 Muse 主动拉取，网关不主动连 Muse。**

## 全链路

```
你发消息
  │
  ▼
Telegram 服务器 ◀──getUpdates 长轮询（每 bot 一个线程）── VPS 网关
                                                            │ 白名单过滤
                                                            │ （主人/白名单私聊、
                                                            │  群内定向消息）
                                                            ▼
                                                       SQLite 队列（pending）
                                                            │
   Muse hook（运行时托管，虚拟机之外）每 5 秒 GET /peek ───┘
        │ 有新消息 → wake（只看计数，不看内容）
        ▼
   agent 回合：queue.py claim（Bearer client token 领取，10 分钟租约）
        │ 处理：tg.py 发 typing / 进度编辑 / 最终回复（直连 Telegram API）
        ▼
   queue.py done / fail（校验 claim_token，防重复回复）
```

## 为什么这样设计

- **Muse 虚拟机会被频繁替换**，在里面跑常驻监听进程必死；hook
  运行器在虚拟机之外、5 秒一轮，是唯一可靠的“门铃”。所以接收侧
  放在不休眠的 VPS 上，hook 只负责拉。
- **hook 拿不到任何凭据**，所以 `/peek` 只返回计数（队列与任务
  总线的 pending 数、epoch，可按 `bot_id` 过滤），不返回内容；
  内容由醒来的 agent 带 client token 领取。client token 只存
  sha256 在网关配置里，一台 Muse 一个，只能领自己 bot 的
  队列；任务总线是唯一可跨 client 派活的通道（可用
  `bus_cross_client: false` 关闭），任务带
  `origin_user_id`/`origin_role` 标明最初是谁派的、什么等级，
  执行方不越级。
- **一个 bot 只能有一个 getUpdates 消费者**，网关做唯一消费者，
  多台 Muse 不会互相抢更新。offset 在整批处理后才推进，崩溃
  重放靠 `(bot_id, update_id)` 去重吸收。
- **领取带租约**：agent 处理到一半虚拟机没了，10 分钟后消息
  自动可重领；done/fail 校验 claim_token，租约被接管后旧回合
  不会误报完成、不会重复回复。
- **白名单在入队前过滤**：陌生人私聊、群里没 @ 到 bot 的消息
  直接丢弃，根本不唤醒 agent——省成本，也挡提示注入。匿名
  管理员消息（`sender_chat`，没有数字 `user_id`）同样丢弃；
  编辑过的消息按新消息处理，可能再次触发回复。

部署与运维见 [vps.md](vps.md)，设计细节见
[architecture.md](architecture.md)。
