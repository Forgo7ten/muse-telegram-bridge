# 如何创建并提供 Cloudflare API Key（token）

本项目推荐你自备一个**限定权限**的 Cloudflare API token。拿到 token 后，脚本会自动完成 Cloudflare 一侧的全部配置；你只需要创建 token 并安全地把它交给 Muse（或放进你自己机器的 `.env`）。

## 第一步：创建 token（约 2 分钟）

1. 登录 [Cloudflare 后台](https://dash.cloudflare.com)，建议先给账号开启两步验证（D1 里会存消息文本）。
2. 右上角头像 → **My Profile** → **API Tokens** → **Create Token**。
3. 以 **“Edit Cloudflare Workers”** 模板为起点（点它旁边的 Use template）。
4. 在权限列表里再加一条：**Account → D1 → Edit**。最终需要的权限是：
   - Workers Scripts: Edit（上传/更新 Worker、启用 workers.dev 路由）
   - D1: Edit（建库、建表、队列读写）
   - Account Settings: Read（模板已含；查账号与子域名）
5. **Account Resources** 选你的账号（有多个账号时只选要用的那个）。
6. 可选：设 TTL（如 90 天）方便轮换；**不要**加 IP 限制（Muse 出口 IP 不固定，加了会连不上）。
7. 点 Continue → Create Token。**token 只显示一次**，立刻复制保存。

## 第二步：把 token 交给 Muse（不要发到聊天里）

两种安全方式，任选其一：

- **方式一（推荐，Muse 部署）**：点 Muse 发给你的安全录入链接，把 token 输进去。它直接进入 Muse 保险库（`custom.cloudflare`），Muse 本身看不到 token 值，请求时由代理换入。
- **方式二（你自己机器上跑脚本）**：`cp .env.example .env`，把 token 填进 `.env` 的 `CF_API_TOKEN`，账号 id 填 `CF_ACCOUNT_ID`（后台任意页面 URL 里那串）。`.env` 已被 gitignore，不要提交到任何仓库。

## 第三步：部署并验证

拿到 token 后，Muse（或你自己）运行：

```bash
python3 tools/doctor.py     # 先验 token 与权限，缺什么直接报修复办法
python3 tools/deploy.py --bot-username <用户名> --bot-id <id> --owner-ids <你的user_id>
```

`deploy.py` 会自动完成：权限预检 → 创建/复用 D1 数据库并建表 → 初始化空 D1 白名单 → 准备 webhook 密钥 → 上传 Worker 并绑定 D1、密钥与 bot 路由设置→ 启用 workers.dev 路由 → 写 `tools/config.json` → 验证 `/health` 与 `/peek`。幂等可重跑。

在 BotFather 创建 bot，并把 bot token 存入 Muse 保险库。部署后按 [README 的共同步骤](../README.zh-CN.md#共同步骤hookwebhook验证)注册 hook、设置 webhook 并验证。

## 常见问题

- **doctor 报 token 被拒（401）**：token 抄错、过期或被 revoke。重新创建一个再录入。
- **doctor 报缺权限（403）**：回后台编辑 token，补上上面三条权限（注意 D1 要选 Edit 不是 Read）。
- **doctor 报没有 workers.dev 子域名**：后台 Workers & Pages 点一次 “Choose a subdomain”，或部署时加 `--workers-subdomain <名字>` 让脚本尝试设置。
- **token 泄露了怎么办**：后台 API Tokens 里立刻 revoke，建新 token 重新录入即可；Worker 与队列数据不受影响。
