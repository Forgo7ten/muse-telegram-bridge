# Workers & Pages：子域名、手动建 Worker、fork 导入

## 先分清 Workers 和 Pages

Cloudflare 后台的 “Workers & Pages” 是同一个入口下的两种产品：

- **Workers**：跑代码的无服务器函数。本项目用的是它——接收 Telegram webhook、读写 D1 队列。
在 **Workers** 下创建项目和配置 D1 绑定。

## 创建 workers.dev 子域名（每个账号一次）

Worker 需要一个公开地址才能收 webhook，免费方案是 `workers.dev` 子域名：

1. 后台 → **Workers & Pages**。
2. 首次进入会提示 **Choose a subdomain**，选一个名字（如你的昵称），确认。
3. 之后每个 Worker 的地址就是 `https://<worker名>.<你的子域名>.workers.dev`。

`tools/deploy.py` 会自动检测子域名并启用每个 Worker 的 workers.dev 路由；只有账号从未设过子域名、且 API 设置被拒时，才需要你手动点这一次。

## 手动创建 Worker（不想用脚本时）

1. Workers & Pages → Create → Workers → Create Worker，命名 `muse-telegram-worker`，Deploy。
2. Edit code，把 `worker/worker.js` 全部粘贴进去，Deploy。
3. Storage & Databases → D1 → Create database，命名 `muse-telegram-queue`；在它的 Console 里执行 `worker/schema.sql` 全部内容。
4. Worker → Settings → Bindings：加 D1 绑定，变量名 `DB`，选刚建的库。
5. Worker → Settings → Variables and Secrets：加 `BOT_USERNAME`、`BOT_ID`、`STRICT_COMMANDS=1`，跨 bot 接收还需要 `PARTNER_CHAT_IDS`；设置 `WEBHOOK_SECRET` 并在本地保留同一份 secret。按[手动配置](self-managed.md#路径一全手动cloudflare-后台点选)把主人的数字 Telegram ID 写入 D1 白名单。
6. Settings → Domains & Routes：确认 workers.dev 已启用；浏览器打开 `https://<worker>.<子域名>.workers.dev/health` 应返回 `{"ok":true}`。
7. 把 `tools/config.json` 填好（参考 `tools/config.example.json`），再按 README 的共同步骤装 hook、设 webhook。

更推荐用脚本（`deploy.py`）做完以上全部，手动路径适合想逐项看清的人。

## Fork 仓库后在 Cloudflare 导入，可以吗？

**部分可以。** Cloudflare 的 Workers Builds 支持把 GitHub 仓库连到 Worker：push 后自动跑 build command 与 deploy command（默认 `npx wrangler deploy`）。对纯代码项目这等于一键部署，但本项目不止代码，还需要：

- 一个已存在的 D1 数据库及其 ID（写进 wrangler 配置的绑定）；
- D1 表结构已应用（schema）；
- 运行时 secret（`WEBHOOK_SECRET`）——构建变量与运行时 secret 是分开的，secret 要单独设置；
- Telegram webhook 指向 Worker；
- Muse 侧的 hook 注册与队列凭据。

这些 Workers Builds 都不会替你完成。所以 fork + 导入只能自动化“以后每次 push 重新部署 Worker 代码”这一段，首次开通仍需脚本或手动补齐上面几项。

### 推荐的 fork 自动化：GitHub Actions

本仓库内置 `.github/workflows/deploy.yml`，fork 后即可用它完成首次部署与后续更新：

1. Fork 本仓库到你的 GitHub。
2. 仓库 Settings → Secrets and variables → Actions，添加：
- `CF_API_TOKEN`：按 `docs/cloudflare-key-setup.md` 创建的限定权限 token；
- `CF_ACCOUNT_ID`：你的账号 id；
- `WEBHOOK_SECRET`：每个桥固定保存的随机 webhook secret；更新已有桥须使用当前的值；
- `BOT_TOKEN`（可选）：bot token，设了 workflow 会顺便设置 webhook。
3. Actions 页手动运行 **Deploy bridge** workflow，填 bot 用户名、bot id、你的 user id。workflow 会运行 `deploy.py`（内含预检），并把非密钥的桥配置写到运行摘要。填入 Worker 名及专用 D1 名；配置跨 bot 接收时还可指定群 ID，并为初次部署设置伙伴 bot ID。
4. 把摘要里的 `d1_id`、`worker_base_url` 等填进 Muse 侧的 `tools/config.json`（或让 Muse 按摘要生成），再启用 hook。

这样 fork 路径与本地脚本路径做的是同一件事，只是执行地点换成了 GitHub 的 runner。

### 用 Workers Builds 做持续部署（可选）

首次部署完成后，如果想让每次 push 自动更新 Worker 代码：

1. Workers & Pages → 你的 Worker → Settings → Build → Connect repository，选 fork 的仓库，生产分支 `main`。
2. Build command 留空；Deploy command 用 `npx wrangler deploy`（仓库的 `wrangler.toml.example` 改名为 `wrangler.toml` 并填入真实 `database_id` 与变量后提交到你的 fork）。
3. 注意：wrangler 部署会按 `wrangler.toml` 覆盖绑定与变量，secret 不受影响（secret 不在 toml 里）。改绑定请改 toml，不要只在后台改，否则下次构建会被覆盖回 toml 的版本。
