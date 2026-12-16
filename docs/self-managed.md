# 自己配置 Cloudflare（不走 Muse 连接器）

为每个 Telegram bot 配置 Worker 和 D1 队列，并用 Muse Cloudflare 连接器或保险库凭据授权 Muse 读写队列。下面提供手动和脚本两种方法。**任何情况下都不要把 token 发到聊天里。**

## 路径一：全手动（Cloudflare 后台点选）

1. 注册/登录 Cloudflare，开启两步验证（D1 里存着消息文本）。
2. **设置子域名**：Workers & Pages → “Choose a subdomain”，选一个名字，记下 `<你的子域名>.workers.dev`。
3. **建 D1**：Storage & Databases → D1 → Create database，命名 `muse-telegram-queue`。进入它的 Console，把 `worker/schema.sql` 的全部内容粘贴执行。在数据库的 Settings 页记下 **Database ID**。
4. **建 Worker**：Workers & Pages → Create → Worker，命名 `muse-telegram-worker`，Deploy 后点 Edit code，把 `worker/worker.js` 全部内容粘贴进去，再 Deploy。
5. **加绑定**：Worker → Settings → Bindings → Add → D1 database，变量名 `DB`，选刚建的库。
6. **加变量与 secret**：Worker → Settings → Variables and Secrets：
   - `BOT_USERNAME`（普通变量）：bot 用户名，不带 @；
   - `BOT_ID`（普通变量）：bot 的数字 id（BotFather 回复里有，或 token 冒号前的数字）；
   - `WEBHOOK_SECRET`（secret）：自己生成一串随机值（如 `openssl rand -hex 32`），同时把同一个值存到仓库根目录的 `webhook-secret.txt`（设置 Telegram webhook 时使用）；
   - `STRICT_COMMANDS`（普通变量）：保持 `1`，群斜杠命令需带本 bot 的用户名；
   - `PARTNER_CHAT_IDS`（普通变量，可选）：接收 bot 派活的负数群 ID，逗号分隔。
   - **白名单单独写入 D1**：确定你的数字 Telegram 用户 ID 后，在 D1 Console 执行下面的初始化语句（示例数字须替换）。用 `queue.py allowlist` 核对和维护角色。

     ```sql
     INSERT OR IGNORE INTO allowlist (user_id, role, note, added_at)
     VALUES (123456789, 'owner', 'initial owner', unixepoch());
     ```
7. **启用 workers.dev 路由**：Worker → Settings → Domains & Routes，确认 workers.dev 已启用。浏览器打开 `https://muse-telegram-worker.<你的子域名>.workers.dev/health`，应返回 `{"ok":true}`。
8. **写 Muse 侧配置**：在 `tools/config.json` 填好 `d1_id`、`account_id`（后台任意页面 URL 里的那串，或 Workers 页右侧显示）、`worker_base_url`、`bot_id`、`bot_username`（参考 `tools/config.example.json`）。
9. **给 Muse D1 访问权**（二选一，见下文），然后按 [README 的共同步骤](../README.zh-CN.md#共同步骤hookwebhook验证)注册 hook 和设置 webhook。

## 路径二：自备 API token + 脚本部署

适合想用脚本部署、但不想用 Muse 连接器 OAuth 的情况。`tools/deploy.py` 和 `tools/queue.py` 支持直连模式（`tools/cf_api.py`）。

1. **建 token**：Cloudflare 后台 → My Profile → API Tokens → Create Token。以 “Edit Cloudflare Workers” 模板为起点，再加一条 **Account → D1 → Edit**。Account Resources 选你的账号。建议设一个 TTL（如 90 天）方便轮换；Muse 的出口 IP 不固定，不要加 IP 限制。
2. **先自检，再部署。** 把 token 放进 `.env`（`cp .env.example .env` 后填写，已 gitignore）或 shell 环境变量，然后：

   ```bash
   python3 tools/doctor.py            # 验证 token 与权限，缺什么直接给出修复办法
   python3 tools/deploy.py --bot-username <用户名> --bot-id <id> --owner-ids <你的user_id>
   ```

   `deploy.py` 会先做权限预检再动手，行为与连接器模式完全一致：建 D1、建表、上传 Worker、启用路由、写 config、验证 `/health` 与 `/peek`。在自己机器上还可加 `--set-webhook`（需环境里有 `BOT_TOKEN`）顺便把 Telegram 指向 Worker。
3. **让 Muse 运行时也能用这个 token**：把 token 通过 Muse 的安全录入卡存为 `custom.cloudflare` 凭据（类型 api_key，放置方式 `header:Authorization:Bearer {}`，主机 `api.cloudflare.com`），然后在 Muse 侧设置环境变量 `CF_VIA_VAULT=1`。之后 `queue.py` 发出的请求只带 `{}` 占位符，Muse 代理会在发送时换入保险库里的 token，agent 本身看不到 token 值。
4. 按 [README 的共同步骤](../README.zh-CN.md#共同步骤hookwebhook验证)注册 hook 和设置 webhook。

## 给 Muse D1 访问权的两种方式对比

| | Muse 连接器 OAuth | 自备 API token |
|---|---|---|
| 你要做的事 | 点一次授权链接 | 后台建 token + 安全卡录入 |
| 凭据存放 | Muse 连接器托管 | Muse 保险库 / 你本机环境变量 |
| 权限范围 | 连接器授权范围 | 你建 token 时划定的范围 |
| 撤销 | 在 Muse 里断开连接 | 后台 revoke token |
| 适用 | 默认推荐，省事 | 想完全自控权限与轮换时 |

## 安全提醒

- 这个 token 能改 Worker 和读写 D1（即消息内容），按密码级别保管：不进聊天、不进 git、不进普通配置文件。`tools/config.json` 只放 id 和 URL，不放 token。
- 路径一里手填的 `WEBHOOK_SECRET` 与本地 `webhook-secret.txt` 必须一致，否则 Telegram 投递会被 Worker 以 401 拒绝（排查见 `docs/troubleshooting.md`）。
- token 泄露或疑似泄露时：后台立即 revoke，建新 token，更新保险库/本机环境变量即可，Worker 与队列数据不受影响。
