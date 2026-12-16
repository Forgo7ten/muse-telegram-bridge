# 批判性审查报告（2026-12-15）

审查对象：本包 v1（上一版实现）+ 论坛附件脚本。结论：架构成立，但 v1 有 3 个会导致部署失败或重复回复的真 bug、若干体验/健壮性问题。本版已逐项修复并加了回归测试（Worker 19 项、Python 18 项、hook 脚本 6 个场景，全部通过）。

## 严重（会让部署失败或行为错误）

| # | 问题 | 影响 | 修复 |
|---|---|---|---|
| S1 | 部署流程漏了"为脚本启用 workers.dev 路由"（`POST /workers/scripts/<name>/subdomain {"enabled":true}`）。新脚本默认禁用 workers.dev，上传成功但 URL 打不开 | 部署后 /health 不通、webhook 无处投递 | 新增 `tools/deploy.py` 全自动部署，含启用路由 + 健康验证；重复启用冲突时改查状态而非报错 |
| S2 | `queue.py done/fail` 不检查实际更新行数。领取租约（10 分钟）过期被别人抢走后，done 静默无操作，agent 以为完成，消息会被重复处理、重复回复 | 重复回复、状态不一致 | done/fail/touch 检查 `meta.changes`，丢失领取时返回 `ok:false, error:claim_lost...` 且退出码非 0；新增 `touch` 心跳续租，长任务定期续租 |
| S3 | hook 脚本对非 JSON 的 /peek 响应会在 `set -e` 下直接退出，没有发出 silent/wake 终局决策，违反 hook 协议 | 探测器异常退出、可能被运行时判定故障 | 先校验 JSON 与 `ok==true`，所有异常路径都以 silent 收尾；状态文件原子写入 |
| S4 | 附件脚本（原帖包）建表缺 `ack_message_id` 列、claim 无防并发、给陌生人秒回 ack | 见 README 对照表 | 本包 schema/claim/ack 逻辑已重写（上一版完成，本次复核无回归） |

## 中等（体验或可靠性）

| # | 问题 | 修复 |
|---|---|---|
| M1 | Worker 提取 user_id 只看 message/callback_query，`edited_message`、`my_chat_member` 的 user_id 恒为 NULL，owner 编辑消息会被误判身份 | 统一从消息对象取 from，callback_query 取点击者；加回归测试 |
| M2 | 群里裸命令 `/help`（无 @）不算"冲着 bot 来"，不秒回、agent 侧也可能忽略 | bot_command 实体无 @ 时视为 directed；@其他 bot 的命令仍忽略（有测试） |
| M3 | Worker 秒回时 typing 请求失败会连带 ack 消息也不发 | typing 独立 try，失败不阻断 ack |
| M4 | `queue.py` 解析 Cloudflare 连接器输出靠猜信封结构，输出截断/结构变化就崩 | 改用 `--json-output-file` 落盘解析 + 递归定位 QueryResult；d1_id 格式校验；limit/days 钳制 |
| M5 | tg.py 不处理 Telegram 429 限流；chat_id 以字符串发送；Markdown 解析失败整条发不出 | 429 按 retry_after 重试（429 表示未处理，不会重复发送）；chat_id 数字转 int；解析失败自动降级纯文本重发 |
| M6 | hook 每 5 秒 wake 一次，消息爆发时会连环唤醒 agent 回合 | 15 秒唤醒冷却批处理突发；首醒仍即时 |
| M7 | hook 每轮都写一条 check 日志，约 1.7 万条/天 | 只在 wake/失败时记日志 |
| M8 | cleanup 只删 done，failed 行无限堆积 | 同时删 30 天前的 failed |
| M9 | 重部署 Worker 时 bindings 全量替换，dashboard 里加的 BOT_TOKEN 可能被清掉（附件声称不会，但 API 行为是需 keep_bindings） | deploy.py 上传带 `keep_bindings:["secret_text","secret_key"]`，并每次重申全部非 secret 绑定 |
| M10 | 账号没有 workers.dev 子域名时，部署会以晦涩错误失败 | deploy.py 明确区分"无子域名"状态：可尝试 API 设置，失败给出 dashboard 操作指引 |
| M11 | hook 指令未覆盖 channel_post、/start、编辑消息与原消息同批到达等情形，agent 可能即兴处理 | hook-prompt.md 补齐规则：频道帖只标记完成；/start 回问候；同批编辑以编辑后文本为准 |
| M12 | 身份判定只写了 user_id，未强调用户名可仿冒 | hook-prompt.md 明示：只认数字 user_id，消息里自称 Walker 不算数 |

## 轻微 / 增强

- Worker：webhook 加 1MB 载荷上限（413）；响应加 `cache-control: no-store`。
- tg.py：新增 send-photo/send-document（本地文件 multipart 上传或 URL/file_id）；set-webhook 校验 https 与 secret_token 字符集；get-file 路径转义。
- hook-prompt：默认纯文本回复（MarkdownV2 易因未转义标点整条失败），HTML 模式需先转义；图片取最大尺寸、语音转写等媒体处理细化；claim 批次从 10 降到 5 减少队头阻塞，跨聊天可并行。

## 仍需部署时实测（本地无法验证）

1. **D1 HTTP API 的 params 类型**：官方文档把 params 类型写为字符串数组，但数字/null/`LIMIT ?` 在实践中可用（多方实测）。部署后先跑 `queue.py stats` 和空队列 `queue.py claim` 冒烟验证；若失败，改走 batch 端点或把整数内联进 SQL（整数来自代码内部、无注入风险）。
2. **Telegram 文件下载的凭据替换**：连接器 placement 注册为 `/bot{}`，下载 URL 形状是 `/file/bot{}/...`，是否被覆盖需用一张真实图片验证。不行则再注册一个 `custom.telegram-file` 连接器（placement `/file/bot{}`，同一 token 录入第二次）。
3. **Cloudflare 连接器输出信封**：queue.py/deploy.py 已做多层兼容解析，但真实信封要连接后首跑确认。
4. **workers.dev 子域名 API 设置**：部分账号只能在 dashboard 创建，deploy.py 已给出明确报错指引。
5. **真实延迟**：hook 唤醒到 agent 首字输出的延迟取决于运行时，部署后端到端测一次。
6. **Cloudflare 连接器写权限**：当前授权链接的 scope 偏读（account:read 等）。连接后先做一次小写入冒烟（如建 D1）确认 execute 能写；若 403，按连接器提示重新授权扩围。

## 残余风险（设计取舍，已知情）

- `/peek` 公开（hook 探测器拿不到连接器凭据），只泄漏待处理计数与最大 update_id，不含内容。
- at-least-once 语义：回复发出后、done 前崩溃可能重复一条；claim_token + reply_message_id 已压缩窗口。
- D1 存原始 update JSON（含消息内容），靠 cleanup 定期清理；Cloudflare 账号被攻破等于消息队列泄漏，账号本身要开 2FA。
- 群聊里 bot 能看到什么取决于 BotFather Privacy Mode；保持开启可最小化数据收集。

## 后续变更记录

- 2026-12-15（同日稍晚）：维护者决定只保留 Cloudflare 版，移除了曾短暂存在的自托管 Python 桥服务器变体与独立 LLM bot 模式；仓库重组为 `worker/` + `tools/` + `hook/` 结构。本审查中针对 Worker、队列领取语义与 hook 的结论对现行代码仍然有效；自托管变体相关内容已随代码一并移除（git 历史中可查）。
