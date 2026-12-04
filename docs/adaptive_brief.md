# Adaptive Brief Engine (`insightbot/adaptive_brief`)

> 状态：开发与团队实测中（分支 `feat/adaptive-brief-mvp`，工作区 `/Users/mikawang/Projects/InsightBot-signal-desk`），与 `main` 生产分支（`scripts/app.py`、`insightbot/cli.py`）完全隔离，无运行时耦合。

统一自适应情报简报引擎，面向具体品牌/客户项目提供**双层交付（精炼 HTML 邮件 + 只读 HTTPS 事实页）**、**可插拔取数插件**与**邮件回复驱动的轻自学习闭环**。

## 模块结构

| 模块 | 职责 |
|---|---|
| `insightbot/adaptive_brief/models.py` | 统一事实协议（`TextFact`、`MetricFact`、`Finding`、`VisualSpec`、`BriefPackage`）、Profile/Memory 读写与日期型 `profile_rev`（`YYYYMMDD-NN`）快照 |
| `insightbot/adaptive_brief/connectors.py` | 插件注册表（`CONNECTOR_REGISTRY`）、DMXAPI 网页搜索、JustOneAPI 小红书主源（含自动备源回退）、千瓜本地席位探测 |
| `insightbot/adaptive_brief/connectors_ext.py` | 扩展取数插件：JustOneAPI 抖音/微信/B站/电商（京东·淘宝）、公开 RSS/Atom、TikHub（小红书+抖音）、Rnote（小红书备源）、大家啦/极致了（微信补充源） |
| `insightbot/adaptive_brief/synthesizer.py` | 基于 DMXAPI 结构化 JSON 输出的观点综合、去重增量（Episodic Delta）与硬证据绑定（丢弃无有效 `fact_id` 支撑的结论） |
| `insightbot/adaptive_brief/renderer.py` | 前端邮件 HTML/纯文本与后端只读事实页（图表、证据抽屉、CSV 导出）渲染；严格隔离运维日志、成本与内部规则 |
| `insightbot/adaptive_brief/delivery.py` | 腾讯云静态私密路径发布（`https://mika.wang/.../briefs/<token>.html`）、SMTP SSL 邮件发送（支持 `To` + 去重 `Cc`）、IMAP 回复轮询与三层权限规则协调器 |
| `insightbot/adaptive_brief/adhoc.py` | 轻量单次取数入口（不依赖项目 `profile.yaml` 与 `AutomationHub`；默认纯数据接口零 DMXAPI），提供 `social-fetch` 与 `adhoc` 入口，输出 `facts.json` + `evidence.md`（可选 `--with-web` / `--synthesize`） |
| `scripts/social-fetch` | 可直接执行的单次多平台社媒/电商取数 CLI（支持软链接到 `~/.local/bin/social-fetch` 全局调用） |
| `insightbot/adaptive_brief/cli.py` | 命令行入口：`run`、`adhoc`、`connectors`、`poll-feedback`、`apply-feedback` |

## 可插拔取数插件与凭据

统一读取环境变量或本机 `chmod 600` 文件 `~/.config/automationhub/vendors.env`（不入 Git；支持把 `DMXAPI_KEY`、`JUSTONEAPI_TOKEN`、`TIKHUB_API_KEY`、`RNOTE_API_KEY`、`JZL_API_KEY` 全部汇总在同一个 `vendors.env` 中，方便跨机使用）：

| 插件名 | 覆盖范围 | 鉴权来源 | 缺 Key / 异常行为 |
|---|---|---|---|
| `web_search` | 公开网页检索与正文抽取 | `DMXAPI_KEY`（`~/.config/automationhub/dmxapi.env`） | 失败记入 `run_log.json`，不中断整轮 |
| `rss` | 公开 RSS/Atom 源（零成本） | 无 | `feedparser` + stdlib XML 回退 |
| `justone_xhs` | 小红书 30 天搜索量、笔记详情与评论 | `JUSTONEAPI_TOKEN`（或 `~/.workbuddy/mcp.json`） | 失败自动尝试 `rnote_xhs` / `tikhub_social` 兜底 |
| `justone_douyin` | 抖音视频搜索、互动中位数与评论 | 同上 | 降级记入 `run_log.json` |
| `justone_wechat` | 微信公众号文章搜索（form-POST） | 同上 | 降级记入 `run_log.json` |
| `justone_bilibili` | B 站视频搜索与播放统计 | 同上 | 降级记入 `run_log.json` |
| `justone_commerce` | 京东与淘宝商品供给与代表品牌快照 | 同上 | 降级记入 `run_log.json` |
| `qiangua` | 千瓜本地席位检测 | 本地席位状态 | 过期时透明 `skipped` |
| `tikhub_social` | TikHub 小红书（`app_v2/search_notes`）与抖音（POST `fetch_general_search_v1`） | `TIKHUB_API_KEY` | 缺 Key 跳过；需实付余额 |
| `rnote_xhs` | Rnote 小红书备源（`X-API-Key`） | `RNOTE_API_KEY` | 缺 Key 跳过；上游 503 不计费且降级 |
| `jzl_wechat` | 大家啦/极致了微信补充源（默认 `/fbmain/monitor/v3/kw_search`，支持 `endpoint_url` 覆盖） | `JZL_API_KEY`（可选 `JZL_VERIFY_CODE`） | 缺 Key 跳过 |

其他依赖配置（均位于本机 `chmod 600` 目录，严禁入库）：
- 邮件收发：`~/.config/automationhub/mailer.env` 或回退 `~/.config/workmail/gmail.env`
- 只读静态发布：`~/.config/automationhub/status-push.env`（输出 `https://mika.wang/<private-path>/briefs/<token>.html`，含 `noindex` 与 `no-referrer`）
- 项目运行态：`~/.local/state/insightbot-adaptive/projects/<project_id>/`（含 `profile.yaml`、`revisions/`、`memory.json`、`issues/`）

## 三层邮件回复权限

在各项目 `profile.yaml` 的 `delivery` 下配置：
1. `trusted_editors`（主理人）：回复邮件经 IMAP 抓取后直接触发冲突覆写式 Profile 协调（更新 `procedural.guidelines` 与检索词并存档新 `profile_rev` 快照）。
2. `team_members`（内部同事）：回复仅入 `memory.json` 的 `team_suggestions` 队列，由调度脚本单独发提醒邮件给主理人，**不自动改写 Profile**。
3. 其余外部发件人：隔离至 `pending_feedback`，不改写 Profile、不自动回复。

## 读者面与安全边界

- 读者可见的 HTML 邮件与只读网页**严禁出现**：API 估算成本、连接器错误表、内部 `guidelines` 拆解、`MVP`/轮次编号（如 `R4`）、`profile_rev` 版本串、原始全文转储。运维诊断仅写入本地 `issues/<issue_id>/run_log.json`。
- 外部检索词与只读网页不得包含客户未公开预算、报价、SOW 或内部未定名单。

## 常用命令与验证

```bash
# 单元测试与语法检查
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m pytest -q tests/test_adaptive_brief.py -p no:cacheprovider
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m compileall -q insightbot/adaptive_brief

# 本地 Dry Run（不发邮件、不发布网页、不轮询 IMAP）
env -u PYTHONPATH PYTHONPATH=. /Users/mikawang/AutomationHub/.venv/bin/python -m insightbot.adaptive_brief run --project sunlife --dry-run --no-publish --no-poll

# 仅轮询邮件回复
env -u PYTHONPATH PYTHONPATH=. /Users/mikawang/AutomationHub/.venv/bin/python -m insightbot.adaptive_brief poll-feedback --project sunlife

# 查看当前机器可用连接器与凭据就绪状态（不打印密钥明文、零调用）
./scripts/social-fetch status

# 可选：软链接到本机 PATH，随时随地直接敲 social-fetch
ln -sf "$(pwd)/scripts/social-fetch" ~/.local/bin/social-fetch

# 单次纯数据取数：默认 小红书 + 抖音 + 微信（零 DMXAPI，输出 facts.json + evidence.md）
social-fetch "主题名称" -k "关键词1,关键词2"

# 用平台短名自选来源（支持 xhs / douyin / wechat / bili / commerce / tikhub / rnote / jzl / rss / web）
social-fetch "主题名称" -k "关键词1,关键词2" -p xhs,douyin,commerce,jzl -n 2 -o ./tmp-evidence

# 仅在显式需要时启用 DMXAPI（--with-web 追加网页检索，--synthesize 额外输出 brief.md 与 evidence.html）
social-fetch "主题名称" -k "关键词1,关键词2" --with-web --synthesize

# 等价模块入口（向后兼容）
env -u PYTHONPATH PYTHONPATH=. python3 -m insightbot.adaptive_brief connectors
env -u PYTHONPATH PYTHONPATH=. python3 -m insightbot.adaptive_brief adhoc \
  --topic "主题名称" \
  --keywords "关键词1,关键词2" \
  --connectors "xhs,douyin,wechat"
```

## 当前定时试跑入口

- **Sun Life 团队测试期（2026-12-03 至 2026-12-09，每日 11:00 CST）**：由 Mac mini `launchd` 任务 `com.mikawang.automationhub.sunlife-brief-pilot` 调用 `~/AutomationHub/scheduled/sunlife_brief_pilot.py`（硬日期窗、同日幂等锁、失败仅告警主理人）。
