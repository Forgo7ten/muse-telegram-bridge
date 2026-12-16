# muse-telegram-bridge

[![CI](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Forgo7ten/muse-telegram-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare-Workers%20%2B%20D1-orange.svg)](https://workers.cloudflare.com/)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)

通过 Cloudflare Worker + D1 消息队列，把 Telegram Bot 接到 [Muse](https://muse.ai)（Meta 的个人智能体）——**不需要你运行或维护任何服务器**。

[English](README.md)

**群内派活：** A 发 `/task@TargetBot <完整任务>` 指定 B。B 处理后回复群里的派活消息。[配置指南](docs/multi-bot-orchestration.md)

```
Telegram ──webhook──▶ Cloudflare Worker ──▶ D1 队列
                                                ▲
              Muse hook 每 5 秒查 /peek ──────────┘
              agent 唤醒 → 领取消息 → 调 Telegram API 回复 → 标记完成
```

## 目录

- [项目介绍](#项目介绍)
- [功能](#功能)
- [架构](#架构)
- [前置条件](#前置条件)
- [安装](#安装)
  - [路线 A：自备 API token + 脚本（推荐）](#路线-a自备-api-token--脚本推荐)
  - [路线 B：Muse Cloudflare 连接器（OAuth）](#路线-bmuse-cloudflare-连接器oauth)
  - [路线 C：后台手动配置](#路线-c后台手动配置)
  - [共同步骤：hook、webhook、验证](#共同步骤hookwebhook验证)
- [使用](#使用)
- [配置参考](#配置参考)
- [故障排查](#故障排查)
- [开发](#开发)
- [安全](#安全)
- [许可证](#许可证)

## 项目介绍

Telegram 把消息投递给 Cloudflare Worker。Worker 验证权限后写入 D1；Muse hook 在 agent 虚拟机之外轮询，发现可领取的消息就唤醒 agent。agent 领取消息，通过 Telegram Bot API 回复并标记完成。

## 功能

- **零运维**——只有 Cloudflare Worker + D1；每 5 秒轮询一次，每个桥约使用 1.7 万次请求/天。
- **自助友好**——用你自己划定权限的 Cloudflare API token 一条脚本部署（`tools/deploy.py`），用 `tools/doctor.py` 自检；也可以用 Muse 的 OAuth 连接器，或在后台全手动配置。
- **同一条状态消息**：长任务由 agent 发一条状态消息，再编辑进度和结果。
- **群聊安全**——群里只回复 @bot、回复 bot 消息、发给本 bot 的命令；Bot 隐私模式保持开启。
- **白名单 + 信任分级**：本地 D1 白名单是唯一权限来源，只认数字 ID。区分主人、成员与合作 bot；部署仅初始化空表，主人在 Telegram 或本地维护。
- **持久队列**：Telegram 重复投递按更新 ID 去重。同一聊天用领取令牌及可续期的 10 分钟租约顺序处理；中断后可在租约到期时重试。
- **密钥卫生**——将 token 保存到本机环境或 Muse 保险库，不要发到聊天或提交到 Git。

## 架构

| 组件 | 职责 |
|---|---|
| `worker/worker.js` | 校验 webhook、按本地 D1 白名单与消息目标过滤、去重入队、提供 `/peek` 计数 |
| D1 `updates` 表 | 持久队列：`pending → processing → done/failed`，领取令牌、租约、重试 |
| `hook/telegram-queue.sh` | Muse hook：每 5 秒查 `/peek`，有可领取消息时唤醒 agent（15 秒冷却，永远给出 silent/wake 决策） |
| `hook/hook-prompt.md` | agent 被唤醒时的常驻指令（领取 → 回复 → 完成、信任分级） |
| `tools/deploy.py` | 幂等部署：D1 + 建表、上传 Worker、启用 workers.dev 路由、写配置、验证；可选 `--set-webhook` |
| `tools/doctor.py` | 自检诊断：token 有效性、权限、配置、Worker 健康、队列状态（`--write-test` 验证写权限） |
| `tools/queue.py` | agent 侧队列客户端（claim / touch / done / fail / stats / cleanup） |
| `tools/tg.py` | Telegram Bot API 工具（发送、派活、编辑、输入中、下载媒体、webhook 和 bot 资料管理） |
| `tools/cf_api.py` | Cloudflare API 访问层：Muse 连接器模式，或用你的 API token 直连 |

细节见 [docs/architecture.md](docs/architecture.md)；消息全链路讲解见 [docs/how-it-works.md](docs/how-it-works.md)。

## 前置条件

- **Muse**，且本仓库已放在工作区（`~/workspace/muse-telegram-bridge`）。
- **一个免费 Cloudflare 账号**——不用绑卡、不用域名。建议开两步验证（D1 里存着消息文本）。账号需要一个 `workers.dev` 子域名（没有的话在后台点一次即可）。
- **一个专用 Telegram bot**，用 [@BotFather](https://t.me/BotFather) 的 `/newbot` 新建。请用新 bot：webhook 投递与 `getUpdates` 轮询冲突（HTTP 409）。**隐私模式保持开启**（默认）。
- **你的 Telegram 数字 user id（部署前先拿到）**——问 [@userinfobot](https://t.me/userinfobot)，或先给新 bot 发 `/start` 再运行 `python3 tools/tg.py get-updates`（仅在设置 webhook 之前可用），然后确认哪个数字 id 是你的。启用 webhook 前须初始化 D1 白名单；空名单不接收任何人。
- 在自己机器上跑脚本时：**Python 3.10+**（仅标准库，无需安装任何依赖）。

## 安装

为每个 bot 配置一个专用 D1（例如 `--d1-name muse-telegram-dev-b`）。部署会应用 `worker/schema.sql` 并初始化空白名单。

三条路线终点相同：部署好的 Worker + D1 队列、Muse hook、Telegram webhook。选一条路线完成 Cloudflare 侧，然后做[共同步骤](#共同步骤hookwebhook验证)。

### 路线 A：自备 API token + 脚本（推荐）

凭据和权限范围由你自己掌控，全部脚本化。

1. **建一个限定权限的 API token。** Cloudflare 后台 → My Profile → API Tokens → Create Token。以 **“Edit Cloudflare Workers”** 模板为起点，再加 **Account → D1 → Edit**；Account Resources 选你的账号。（所需权限：Workers Scripts: Edit、D1: Edit、Account Settings: Read。）建议设 TTL（如 90 天）；如果 Muse 要用这个 token，不要加 IP 限制（它的出口 IP 不固定）。图文步骤见 [docs/cloudflare-key-setup.md](docs/cloudflare-key-setup.md)。
2. **提供 token。** 在自己机器上：`cp .env.example .env` 并填 `CF_API_TOKEN` 与 `CF_ACCOUNT_ID`（`.env` 已 gitignore），或在 shell 里 export。在 Muse 里：通过 Muse 弹出的安全录入卡把 token 存为 `custom.cloudflare` 凭据，并设置 `CF_VIA_VAULT=1`——请求只带占位符，Muse 代理发送时换入保险库里的 secret。**任何情况下都不要把 token 发到聊天里。**
3. **先自检：**

   ```bash
   python3 tools/doctor.py            # token、权限、配置、Worker 健康
   python3 tools/doctor.py --write-test   # 可选：验证 D1 写权限
   ```

4. **部署：**

   ```bash
   python3 tools/deploy.py --bot-username <用户名> --bot-id <id> --owner-ids <你的user_id>
   ```

   脚本会先做权限预检（缺什么直接报出修复办法），然后建/复用 D1、建表、上传 Worker 并绑定、启用 workers.dev 路由、写 `tools/config.json`、验证 `/health` 与 `/peek`。幂等可重跑。在自己机器上可加 `--set-webhook`（需环境里有 `BOT_TOKEN`），同一次运行顺便把 Telegram 指向 Worker。

   > 用 Wrangler 的同学：`wrangler.toml.example` 是等价的手动部署配置。

### 路线 B：Muse Cloudflare 连接器（OAuth）

1. 打开 Muse 的连接链接并授权：https://agent.meta.ai/connectors/connect/cloudflare
2. Muse 会验证连接并做一个小写入测试；授权范围若为只读，按提示重新授权。
3. 运行与路线 A 第 4 步相同的 `tools/deploy.py` 命令——不设 token 环境变量时，工具自动走连接器。

### 路线 C：后台手动配置

在 Cloudflare 后台点选完成子域名、D1、Worker、绑定与 secret：[docs/self-managed.md](docs/self-managed.md) 有逐项清单。完成后按路线 A 第 2 步（保险库 token）或路线 B（连接器）给 Muse D1 访问权，填好 `tools/config.json`，再做共同步骤。

### 共同步骤：hook、webhook、验证

1. **把 bot token 注册到 Muse。** Muse 会注册 `custom.telegram-bot` 保险库凭据并弹出安全录入卡；把 BotFather 的 token 输进去（它不会进入聊天或磁盘）。Muse 用 `tools/tg.py get-me` 验证，再用 `tg.py set-commands` / `set-profile` 设好 bot 命令菜单与简介，无需去 BotFather 点菜单。
2. **装 hook。** 把 `hook/telegram-queue.sh` 复制到 `~/hooks/scripts/telegram-queue.sh`（chmod 755），在 Muse hook 系统里注册：轮询间隔 **5 秒**，唤醒提示词用 `hook/hook-prompt.md`。先 dry-run（空队列应返回 `silent`），再启用。
3. **把 Telegram 指向 Worker**（用了 `deploy.py --set-webhook` 的可跳过）：

   ```bash
   python3 tools/tg.py set-webhook --url https://<worker>/tg-webhook --secret-file webhook-secret.txt
   python3 tools/tg.py get-webhook-info
   ```
4. **端到端验证。** 给 bot 发一条私聊，确认 agent 唤醒、队列完成。再试群里的 `/ask@本Bot`；陌生人应被忽略。

## 使用

**和 bot 对话**

- 私聊（主人）：完整的 Muse 能力——随便问，也可以发图片/文档/语音（agent 会下载查看）。
- 群聊：主人和白名单成员可发送 `/ask@本Bot` 或回复 bot。主人可明确要求向合作 bot 派发适合群公开的任务。
- `/start`、`/help` 在私聊可用，群里需发给本 bot。

**运维桥**

```bash
python3 tools/doctor.py                 # 全面健康检查，带修复提示
python3 tools/queue.py stats            # 各状态队列计数
python3 tools/tg.py get-webhook-info    # Telegram 侧投递状态
python3 tools/queue.py cleanup --days 7 # 删除一周前的已完成行
python3 tools/deploy.py --bot-username <u> --bot-id <id> --owner-ids <id>  # 改代码后重部署
```

- **暂停**：在 Muse 里禁用 hook；消息继续安全排在 D1 里。**恢复**：重新启用，积压按顺序排空。

## 配置参考

**环境变量**（`.env` 或 shell；见 `.env.example`）

| 变量 | 含义 |
|---|---|
| `CF_API_TOKEN` | 你的 Cloudflare API token（直连模式）。不设则走 Muse 连接器模式 |
| `CF_ACCOUNT_ID` | Cloudflare 账号 id（直连模式；也可自动发现） |
| `CF_VIA_VAULT=1` | 在 Muse 内：用 `custom.cloudflare` 保险库凭据代替明文 token |
| `BOT_TOKEN` | 本机运行 `tg.py` 或使用 `deploy.py --set-webhook` 时的 Telegram 凭据 |

**`tools/config.json`**（`deploy.py` 写入，已 gitignore；只有 id 和 URL，无密钥）

| 字段 | 含义 |
|---|---|
| `d1_id` / `account_id` | D1 数据库 UUID / Cloudflare 账号 id |
| `worker_name` / `worker_base_url` | Worker 脚本名与 `https://…workers.dev` 地址 |
| `bot_id` / `bot_username` | Telegram bot 身份（用户名不带 @） |

**Worker 绑定**（`deploy.py` 设置或手动添加）

| 绑定 | 类型 | 含义 |
|---|---|---|
| `DB` | D1 | 队列数据库 |
| `WEBHOOK_SECRET` | secret | 与 Telegram `X-Telegram-Bot-Api-Secret-Token` 头比对的共享密钥 |
| `BOT_USERNAME`、`BOT_ID`、`STRICT_COMMANDS`、`PARTNER_CHAT_IDS` | 变量 | bot 身份和群路由；角色读取 D1 |

## 故障排查

先跑 `python3 tools/doctor.py`——它会定位 token、权限、配置与 Worker 问题并给出修复提示。常见情况（409 webhook/轮询冲突、子域名缺失、队列无响应、重复回复、token 被拒）见 [docs/troubleshooting.md](docs/troubleshooting.md)。

## 开发

```bash
node --test worker/test.mjs                       # Worker 单元测试
python3 -m unittest discover -s tests -v   # 辅助脚本、领取 SQL、doctor 与直连模式测试
```

仓库结构：`worker/`（Worker + 表结构 + 测试）、`tools/`（deploy、doctor、queue、tg、cf_api）、`hook/`（hook 脚本 + agent 提示词）、`tests/`、`docs/`（[架构](docs/architecture.md)、[自助配置指南](docs/self-managed.md)、[故障排查](docs/troubleshooting.md)、[多桥部署](docs/multi-bridge.md)、[多 bot 协作](docs/multi-bot-orchestration.md)、[底层原理](docs/how-it-works.md)、[API key 配置](docs/cloudflare-key-setup.md)、[Workers & Pages 与 fork 导入](docs/workers-pages-setup.md)）。CI 在每次推送时跑两套测试。

## 安全

- 没有 secret 头的 webhook 请求会被拒绝（常数时间比较）。
- `/peek` 按设计公开（Muse hook 运行时没有连接器凭据），但**只返回计数**，永不返回消息内容。
- 队列访问走你划定权限的 API token 或连接器 OAuth 凭据；把凭据放在保险库或本机环境中；妥善保管本机的 `.env` 和 `webhook-secret.txt`，不要提交到 Git。
- 主人权限取自 D1 的 owner 角色，成员和合作 bot 都不会继承主人权限。
- 消息文本在 cleanup 前一直存在 D1 里；请相应保护 Cloudflare 账号（2FA）与 API token（最小权限 + TTL）。token 泄露时在后台 revoke 并换新即可，队列与 Worker 不受影响。

## 许可证

MIT——见 [LICENSE](LICENSE)。
