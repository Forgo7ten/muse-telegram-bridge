# Muse hook 注册指南

本目录包含在 Muse 注册桥所需的轮询脚本、唤醒指令和参数范例。

## 文件

| 文件 | 作用 |
|---|---|
| `telegram-queue.sh` | 轮询脚本（detector）：每 5 秒查 Worker 的 `/peek`，决定 silent / wake |
| `hook-prompt.md` | 唤醒时给 agent 的常驻指令（领取、信任分级、回复流程、收尾） |
| `registration.json` | 注册参数模板（hooks.add 的入参） |

## 注册步骤（Muse 执行）

1. 安装脚本：

   ```bash
   cp hook/telegram-queue.sh ~/hooks/scripts/telegram-queue.sh
   chmod 755 ~/hooks/scripts/telegram-queue.sh
   ```

2. 注册 hook（新 hook 默认禁用）：

   - `id`: `telegram-queue`
   - `script_path`: `~/hooks/scripts/telegram-queue.sh`
   - `poll_interval_secs`: `5`（Muse 允许的最小值）
   - `prompt`: `hook-prompt.md` 的全文
   - `delivery`: 默认回到注册所在的聊天；希望 Telegram 任务的汇报落到主聊天时设为 main

3. 验证：`hooks.dry_run`。部署前（无 `tools/config.json`）应返回 `silent / bridge base URL not configured`；部署后队列为空应返回 `silent`，有待处理消息应返回 `wake / telegram_queue_ready`。dry-run 不会启动 agent、不会写状态。

4. 启用：`hooks.enable`。启用后每 5 秒轮询一次；`hooks.logs` 可看最近的决策记录，`hooks.disable` 随时暂停（消息继续在 D1 排队，不丢）。

## 脚本契约（改脚本时必须守住）

- 每次运行必须以恰好一个 `silent` 或 `wake` 决策结束；网络失败、JSON 异常一律静默，绝不崩溃退出。
- 探测器运行时**没有**任何凭据，所以它只能访问公开的计数接口 `/peek`；不要在脚本里放 token 或调用需要凭据的接口。
- 状态文件在 `~/hooks/state/`；dry-run（`HATCH_HOOK_DRY_RUN=1`）不得写状态。
- 唤醒冷却 15 秒：队列有可领取消息时，探测器在冷却后继续唤醒。各聊天分别受自己的租约控制。

## 多桥

每个桥注册一个 hook：脚本及唤醒回合的环境里设 `TELEGRAM_BRIDGE_CONFIG` 指向该桥的 config、`TELEGRAM_BRIDGE_NAME` 给个短名（决定状态文件名），并为回合指定正确的 `TELEGRAM_BOT_CREDENTIAL`；如果平台只把环境注入检测脚本，须在该注册的指令里明确指定这两个工具的配置与凭据。详见 `docs/multi-bridge.md`。

## 排障

- dry-run 一直报 `bridge base URL not configured`：`tools/config.json` 不存在或缺 `worker_base_url`——先跑 `tools/deploy.py`。
- dry-run `peek_failed`：Worker 不可达或返回异常——查 `tools/doctor.py` 与 Worker 的 workers.dev 路由。
- 启用后不唤醒：看 `hooks.logs` 的决策；再查队列 `tools/queue.py stats` 是否真有 pending。
