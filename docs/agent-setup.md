# Muse Agent 接入与安装指南

本指南面向拿到本仓库的 **Muse Agent**（以及批量接入多台 Muse 的管理员）。前提是 VPS 网关已经部署并运行（VPS 侧部署见 [vps.md](vps.md)）。

## 0. 接入前需准备的信息

从网关管理员（或主人）处获取以下信息：

| 字段 | 说明 | 示例 |
|---|---|---|
| `gateway_base_url` | VPS 网关的 HTTPS 域名（443 端口，无末尾 `/`） | `https://bridge.example.com` |
| `client_id` | 网关分配给本台 Muse 的 client 标识 | `muse-1` |
| `bot_id` | 本 Bot 的数字 ID（即 Bot Token 冒号前的数字） | `123456789` |
| `bot_username` | 本 Bot 的用户名（不含 `@`） | `example_bot` |
| `owner_ids` | 主人的数字 Telegram `user_id` 列表（非用户名） | `[111111111]` |
| `client_token` | 本台 Muse 专属的网关 Bearer Token（明文，**勿进仓库**） | 管理员发放 |
| Telegram Bot Token | 由主人在 Muse Secure Vault 注册为 `custom.telegram-bot` | 仅存 Vault |

> 安全约束：切勿在聊天记录中回显任何明文 Token，切勿将真实 `tools/config.json`、`tools/config-*.json` 或 `client-token` 提交到 git。

---

## 1. 确认仓库目录

默认工作区路径为 `~/workspace/muse-telegram-bridge`（[hook/registration.json](../hook/registration.json)、[hook/telegram-queue.sh](../hook/telegram-queue.sh) 和 [hook/hook-prompt.md](../hook/hook-prompt.md) 均默认指向此路径）：

```bash
cd ~/workspace/muse-telegram-bridge
```

如果仓库放在其他路径，后续注册 Hook 时通过 `TELEGRAM_BRIDGE_CONFIG` 指定配置文件的绝对路径，并同步调整 `hook-prompt.md` 中的工具路径即可。

---

## 2. 写入 Client Token 与 `tools/config.json`

### 2.1 保存 Client Token（权限 `600`，放在仓库外）

```bash
mkdir -p ~/.config/muse-telegram-bridge
chmod 700 ~/.config/muse-telegram-bridge
printf %s '<CLIENT_TOKEN>' > ~/.config/muse-telegram-bridge/client-token
chmod 600 ~/.config/muse-telegram-bridge/client-token
```

> 也可以改用环境变量 `TELEGRAM_BRIDGE_CLIENT_TOKEN`（优先级高于 `client_token_file`）。

### 2.2 生成 `tools/config.json`

参考 [tools/config.example.json](../tools/config.example.json) 创建 `tools/config.json`（已加入 `.gitignore`；**只允许以下字段**，未知字段会被工具直接拒绝）：

```json
{
  "gateway_base_url": "https://bridge.example.com",
  "client_id": "muse-1",
  "bot_id": 123456789,
  "bot_username": "example_bot",
  "owner_ids": [111111111],
  "allowed_ids": [],
  "partner_bot_ids": [],
  "client_token_file": "~/.config/muse-telegram-bridge/client-token"
}
```

---

## 3. 检查 Telegram Bot 凭据与清理旧 Webhook

1. 确认主人已在 Muse Secure Vault 注册了 `custom.telegram-bot` 连接器凭据（`url_path_segment` 为 `/bot{}`，允许主机 `api.telegram.org`）。
2. 验证 Bot 身份并确认没有残留 Webhook（VPS 网关走 `getUpdates` 长轮询，残留 Webhook 会导致 409 Conflict）：

```bash
python3 tools/tg.py get-me
python3 tools/tg.py get-webhook-info
# 若 url 非空，执行删除：
python3 tools/tg.py delete-webhook
```

---

## 4. 安装、验证并启用 Hook（门铃）

### 4.1 安装探测脚本

```bash
mkdir -p ~/hooks/scripts
cp hook/telegram-queue.sh ~/hooks/scripts/telegram-queue.sh
chmod 755 ~/hooks/scripts/telegram-queue.sh
```

### 4.2 注册 Hook（`hooks.add`）

参数模板见 [hook/registration.json](../hook/registration.json)：

- `id`: `telegram-queue`
- `script_path`: `~/hooks/scripts/telegram-queue.sh`
- `poll_interval_secs`: `5`
- `script_timeout_secs`: `30`
- `prompt`: [hook/hook-prompt.md](../hook/hook-prompt.md) 的**全文**
- `env`:
  ```json
  {
    "TELEGRAM_BRIDGE_CONFIG": "~/workspace/muse-telegram-bridge/tools/config.json",
    "TELEGRAM_BRIDGE_NAME": "default"
  }
  ```
- `delivery`: 默认回到注册所在会话；希望汇报统一落到主会话时设为 `main`。

### 4.3 试跑并启用

1. 执行 `hooks.dry_run`：
   - 队列为空时应返回 `silent / no new telegram queue messages`（或首次同步 epoch 的 `silent`）。
   - 若返回 `config_missing` 或 `peek_failed`，先排查第 2 步配置与网关连通性。
2. 试跑正常后执行 `hooks.enable` 正式启用。

---

## 5. 一键自检与可选 Bot 初始化

运行自检脚本，确认所有检查全部 `PASS`：

```bash
python3 tools/doctor.py
```

`doctor.py` 会依次校验：
- `config`：`tools/config.json` 字段完整且 `gateway_base_url` 为合法 HTTPS（或本地回环 HTTP）
- `client_token`：token 文件或环境变量可读
- `telegram/getMe`：Vault 中的 Bot Token 与配置的 `bot_id`/`bot_username` 一致
- `gateway/health` & `gateway/peek`：网关与反向代理可达
- `gateway/auth_stats`：Client Token 鉴权通过
- `gateway/poller`：网关侧该 Bot 的长轮询在线、未卡 409/401 且 `last_poll_at` 新鲜

首次接入可按需初始化 Bot 菜单、简介与多 Bot 协作模式：

```bash
python3 tools/tg.py set-commands        # 设置默认命令菜单（/start /help /status /whoami /allow /deny /list）
python3 tools/tg.py set-profile         # 设置 Bot 简介
python3 tools/tg.py set-bot-to-bot      # 多 Bot 群协作：开启 Bot-to-Bot Communication Mode
python3 tools/bus.py peers              # 查看同网关上所有可达协作 Bot 的 bot_id 与 username
```

---

## 6. 单台 Muse 接入多个 Bot（可选）

若同一台 Muse 同时托管多个 Bot（对应网关同一个 `client_id` 下的多个 `bots[]`）：

1. 为每个 Bot 建独立配置 `tools/config-bot1.json`、`tools/config-bot2.json`（均已被 `.gitignore` 忽略），各自填写对应的 `bot_id` 与 `bot_username`。
2. 在 Secure Vault 为额外 Bot 注册独立凭据（如 `custom.telegram-bot-2`），调用 `tools/tg.py` 时传 `TELEGRAM_BOT_CREDENTIAL=custom.telegram-bot-2`。
3. 为每个 Bot 注册独立 Hook，通过环境变量区分配置与状态文件：
   - Hook 1：`TELEGRAM_BRIDGE_CONFIG=~/workspace/muse-telegram-bridge/tools/config-bot1.json`、`TELEGRAM_BRIDGE_NAME=bot1`
   - Hook 2：`TELEGRAM_BRIDGE_CONFIG=~/workspace/muse-telegram-bridge/tools/config-bot2.json`、`TELEGRAM_BRIDGE_NAME=bot2`

更多拓扑说明见 [multi-bridge.md](multi-bridge.md) 与 [multi-bot-orchestration.md](multi-bot-orchestration.md)。

---

## 7. 常见接入问题速查

| 现象 | 原因与处理 |
|---|---|
| `hooks.dry_run` 报 `config_missing` | `TELEGRAM_BRIDGE_CONFIG` 路径不对，或 `tools/config.json` 缺少 `gateway_base_url` |
| `hooks.dry_run` 报 `peek_failed` | 网关域名不可达、未走 HTTPS 443，或反向代理未转发到网关 |
| `doctor.py` 报 `unauthorized` | Client Token 与网关 `token_sha256` 不一致（注意生成哈希时用 `printf %s`，不要带尾随换行） |
| `doctor.py` 报 `telegram/getMe` 失败或不一致 | Vault 中的 `custom.telegram-bot` 与 `tools/config.json` 的 `bot_id`/`bot_username` 不匹配 |
| `doctor.py` 报 `gateway/poller` 409 | 该 Bot 仍有旧 Webhook 或另有进程在轮询，先执行 `python3 tools/tg.py delete-webhook` |
| 群里发消息没反应 | 确认已 `@bot` / 回复 bot / 发 `/cmd@bot`、发送者在白名单内，且非匿名管理员发言 |
