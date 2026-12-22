# muse-telegram-bridge

[![CI](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![uv](https://img.shields.io/badge/uv-managed-de5fe9.svg)](https://docs.astral.sh/uv/)

通过自有 VPS 上的 Python 网关，把 Telegram bot 接到
[Muse](https://muse.ai)（Meta 的个人 AI 助手）——一个网关
服务多个 bot、多台 Muse，没有请求次数额度。

[English](README.md)

```
Telegram bots ──getUpdates 长轮询（每 bot 一个线程）──▶ VPS 网关
                                                          │ SQLite (WAL)
Muse hook ──GET /peek?client_id=…（只看计数，5s）──▶   │
agent 醒来 ──POST /api/claim（Bearer client token）──▶    队列
agent 回复 ──直连 Telegram Bot API（tools/tg.py）──▶ Telegram
agent ──POST /api/done|fail──▶ 网关
```

## 为什么

Muse 的 agent 跑在会被频繁替换的虚拟机里，在里面跑 Telegram
监听进程必死；hook 运行器在虚拟机之外、5 秒一轮，是可靠的
“门铃”——但那是每台 Muse 约 17k 请求/天，多台 Muse 共用
托管免费额度很快耗尽。自己的 VPS 没有
这个额度：网关长轮询所有 bot、消息落 SQLite 队列，各 Muse
的 hook 主动拉取。虚拟机替换无感知，消息在队列里等几秒即可。

## 特性

- **多 bot、多 Muse、一个网关**——每台 Muse 是一个 *client*，
  有自己的 bearer token（网关只存 sha256），拥有一个或多个
  bot；队列/白名单严格隔离，任务总线是唯一刻意保留的跨
  client 通道（可用 `bus_cross_client: false` 关闭）。
- **秒回 + 流式感**——可选网关即时 ack「收到，正在处理…」，
  随后 typing 指示、工具进度编辑、最终答案渐进编辑成型。
- **群聊安全**——群里只答 @提及、回复 bot 的消息、发给本 bot
  的命令。Privacy Mode 保持开启。
- **白名单 + 信任分级**——只有白名单 user id（网关配置种子 +
  运行时白名单表）能到达 agent；其他人在入队前就被丢弃。
  主人有完整 agent 权限；白名单成员只能对话与只读帮忙，
  拿不到主人隐私、不能代主人做状态变更。主人在 Telegram 里
  用 `/allow`、`/deny`、`/list` 维护白名单。身份只认数字
  `user_id`。
- **多 bot 协作**——同群多个 bot 先仲裁谁主办
  （`bus.py claim-orchestration`），再通过网关任务总线派活、
  汇报，靠只看计数的 `/peek` 唤醒（队列+总线计数一次返回）。
  总线任务带 `origin_user_id`/`origin_role`，派过去的活在执行方
  不会比其来源等级更高。见
  [docs/multi-bot-orchestration.md](docs/multi-bot-orchestration.md)。
- **防重复队列**——claim token + 10 分钟租约 + 心跳续租；两个
  agent 回合绝不会处理同一条消息，租约丢失会被明确检出。
  轮询 offset 持久化，重放靠 `(bot_id, update_id)` 去重。
- **纯标准库 Python，uv 管理**——`pyproject.toml` + `uv.lock`
  锁定环境；网关是 src layout 包
  （`src/muse_telegram_gateway/`，入口 `muse-telegram-gateway`），
  运行时零依赖。
- **密钥卫生**——bot token 只在网关配置（root 所有、仓库外）
  与各 Muse 的 Secure Vault 里；client token 只存哈希。
  绝不进聊天记录和 git。

## 架构

| 组件 | 作用 |
|---|---|
| `src/muse_telegram_gateway/` | 网关包：`config.py` 配置校验（fail closed）、`admission.py` 白名单/定向过滤、`poller.py` 每 bot `getUpdates` 线程、`store.py` SQLite 队列+白名单、`bus.py` 任务总线、`http_api.py`、`telegram.py`、`gateway.py` 门面+`main()` |
| `vps/` | 只放部署件：`config.example.json`、`Caddyfile.example`、`systemd/` 单元 |
| `hook/telegram-queue.sh` | Muse hook：每 5 秒轮询只看计数的 `/peek`（队列+总线计数，可按 `bot_id` 过滤），有新活唤醒 agent |
| `hook/hook-prompt.md` | 唤醒回合的常驻指令 |
| `tools/queue.py` / `tools/bus.py` | agent 侧网关 API 客户端（领取/续租/完成/失败/白名单；总线派活汇报） |
| `tools/tg.py` | Telegram Bot API 工具（发送、编辑、typing、媒体、webhook 管理、bot 资料/命令） |
| `tools/doctor.py` | 自检：配置、token、网关健康、`getMe` 身份核对、经鉴权 `/api/status` 查 poller 状态 |

细节：[docs/architecture.md](docs/architecture.md)、
[docs/how-it-works.md](docs/how-it-works.md)（原理）、
[docs/multi-bridge.md](docs/multi-bridge.md)。

## 前置条件

- 一台 **VPS**，域名已指向它（必须 HTTPS 443——Muse 虚拟机
  出网走代理，裸 IP/自定义端口不可靠），Python ≥ 3.10、
  [uv](https://docs.astral.sh/uv/)、一个做 TLS 的反向代理
  （附 Caddy 示例）。
- **Muse**，仓库放进其工作区。
- 每个 bot 在 [@BotFather](https://t.me/BotFather) 建的**专用
  bot**（`/newbot`），**Privacy Mode 保持开启**。启动前删掉
  已有 webhook（`tools/tg.py delete-webhook`）——webhook 与
  `getUpdates` 冲突报 409。
- 你的数字 Telegram user id，部署前先拿到——问
  [@userinfobot](https://t.me/userinfobot)。网关 fail closed：
  没有主人的 bot 启动即拒绝。

## 安装

完整步骤见 [docs/vps.md](docs/vps.md)。简版：

```bash
# VPS 上：检出、环境、配置、服务
cd /opt/muse-telegram-bridge
uv sync --frozen
sudo cp vps/config.example.json /etc/muse-telegram-gateway/config.json
sudoedit /etc/muse-telegram-gateway/config.json  # bots、主人、token 哈希
sudo cp vps/systemd/muse-telegram-gateway.service /etc/systemd/system/
sudo systemctl enable --now muse-telegram-gateway
# 用 vps/Caddyfile.example 把域名反代到网关
curl https://bridge.example.com/health
```

然后接每台 Muse（完整 Agent 接入指南见
[docs/agent-setup.md](docs/agent-setup.md)）：按 `tools/config.example.json` 写
`tools/config.json`（`gateway_base_url`、`client_id`、`bot_id`、
`bot_username`、`owner_ids`），提供 client token
（`TELEGRAM_BRIDGE_CLIENT_TOKEN` 或 `client_token_file`），把
bot token 注册进 Muse 的 Secure Vault，装 hook
（[hook/README.md](hook/README.md)：5 秒轮询、dry-run、启用），
最后 `python3 tools/doctor.py` 验证。只认当前配置格式——
未知/旧字段直接报错，不忽略。

## 使用

**和 bot 说话**

- 私聊（主人）：完整 Muse 权限——随便问，发图片/文档/语音
  （agent 会下载查看）。
- 群聊：@bot 或回复 bot 的消息。白名单成员都能提问；只有
  主人能指挥做事。
- 命令菜单：`/start`、`/help`、`/status`、`/whoami`，以及
  主人专属 `/allow <user_id>`、`/deny <user_id>`、`/list`。
- 多 bot 群：让一个 bot 叫上其他 bot，它会派活并汇总汇报。

**运维**

```bash
python3 tools/doctor.py                       # 配置/token/网关检查
python3 tools/queue.py stats                  # 队列计数（本 client）
python3 tools/queue.py allowlist list --bot-id <id>
python3 tools/queue.py cleanup --days 7       # 手动清理；网关也会定期自动清理
python3 tools/tg.py get-webhook-info          # 应显示无 webhook
journalctl -u muse-telegram-gateway -f        # VPS 上：轮询与错误
```

- **暂停**：在 Muse 里禁用 hook，消息继续在 SQLite 排队；
  **恢复**：启用 hook，积压按序排空。
- **更新**：`git pull`、`uv sync --frozen`、
  `systemctl restart muse-telegram-gateway`。队列与 offset 不丢。

## 配置

网关配置（`/etc/muse-telegram-gateway/config.json`，见
`vps/config.example.json`）：`listen`（默认 `127.0.0.1:8787`，
代理后回环）、`db_path`、`bus_cross_client`（默认 `true`，
`false` 禁止跨 client 总线派活）、`verify_bots`（默认 `true`，
启动时逐 bot `getMe` 核对，id/username 不一致拒绝启动、网络
错误只告警）、`clients[]`——每个含 `client_id`、
`token_sha256`、`bots[]`（`bot_id`、`username`、`bot_token`、
`owner_ids`，可选 `allowed_ids`、`partner_bot_ids`、
`strict_commands`、`instant_ack`）。

Muse 侧配置（`tools/config.json`，见
`tools/config.example.json`）：`gateway_base_url`、`client_id`、
`bot_id`、`bot_username`、`owner_ids`、`allowed_ids`、
`partner_bot_ids`、`client_token_file`。client token 本体来自
`TELEGRAM_BRIDGE_CLIENT_TOKEN` 或该文件（chmod 600，仓库外）。

## 开发

```bash
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen muse-telegram-gateway --help
bash -n hook/telegram-queue.sh
```

运行时坚持纯标准库；第三方库只在有明确收益时用 uv 接入。

## 安全

VPS 是信任中心：配置里有所有 bot token，数据库里有排队消息
明文——**网关运营者能看到所有排队消息与总线任务**，只加入你
信任运营者的网关（托管别人的 client 又不想让彼此派活时设
`bus_cross_client: false`）。保持系统更新、SSH 只许密钥、
防火墙只开 22/80/443、配置 root 所有、DB 文件 `600`。
client token 有作用域、存哈希、可吊销；白名单过滤在入队前
（匿名管理员 `sender_chat` 消息会被丢弃——身份只认数字
`user_id`；编辑过的消息可能再次触发回复）；`/peek` 公开但
只看计数（client_id 建议难猜）；请求体/并发有上限；日志不含
消息内容与 token。备份 DB 用 `sqlite3 .backup` / `VACUUM
INTO`，不要直接 `cp` 运行中的 WAL 数据库。部署前先读
[docs/vps.md](docs/vps.md#security-boundaries-and-trust-model)，
尤其是让别人的 Muse 接入你的网关之前。

*非官方项目，与 Meta 无关。*

## 许可证

MIT
