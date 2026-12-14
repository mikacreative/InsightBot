# Adaptive Brief Engine (`insightbot/adaptive_brief`)

> 状态：开发与团队实测中（分支 `feat/adaptive-brief-mvp`，工作区 `/Users/mikawang/Projects/InsightBot-signal-desk`），与 `main` 生产分支（`scripts/app.py`、`insightbot/cli.py`）完全隔离，无运行时耦合。

统一自适应情报简报引擎，面向具体品牌/客户项目提供**双层交付（精炼 HTML 邮件 + 只读 HTTPS 事实页）**、**可插拔取数插件**与**邮件回复驱动的轻自学习闭环**。

## 模块结构

| 模块 | 职责 |
|---|---|
| `insightbot/adaptive_brief/models.py` | 统一事实协议（`TextFact`、`MetricFact`、`Finding`、`VisualSpec`、`BriefPackage`）、Profile/Memory 读写与日期型 `profile_rev`（`YYYYMMDD-NN`）快照（`PyYAML` 软依赖，单次取数模式可零第三方依赖运行） |
| `insightbot/adaptive_brief/_llm.py` | 独立 DMXAPI JSON 客户端（优先复用本机 `~/AutomationHub/lib/llm.py`，无 `AutomationHub` 时回退 stdlib 直连，支持跨机脱离 `AutomationHub` 运行） |
| `insightbot/adaptive_brief/connectors.py` | 插件注册表（`CONNECTOR_REGISTRY`，共 18 个连接器）、DMXAPI 网页搜索、JustOneAPI 小红书主源（含自动备源回退）、千瓜本地席位探测 |
| `insightbot/adaptive_brief/connectors_ext.py` | 扩展取数插件：JustOneAPI 抖音/微信/B站/电商（京东·淘宝，支持单选）/微博/知乎/TikTok/YouTube/Reddit/X·Twitter/Instagram、公开 RSS/Atom、TikHub（小红书+抖音）、Rnote（小红书备源）、大家啦/极致了（微信补充源） |
| `insightbot/adaptive_brief/synthesizer.py` | 基于 DMXAPI 结构化 JSON 输出的观点综合、去重增量（Episodic Delta）与硬证据绑定（丢弃无有效 `fact_id` 支撑的结论） |
| `insightbot/adaptive_brief/renderer.py` | 前端邮件 HTML/纯文本与后端只读事实页（图表、证据抽屉、CSV 导出）渲染；严格隔离运维日志、成本与内部规则 |
| `insightbot/adaptive_brief/delivery.py` | 本机直写或 SSH 发布只读静态页（`https://mika.wang/.../briefs/<token>.html`）、国内直连 SMTP SSL/STARTTLS 发信（支持 `To` + 去重 `Cc` 与主理人独立告警）、有界 IMAP `SINCE` + `BODY.PEEK` 回复轮询与三层权限规则协调器 |
| `insightbot/adaptive_brief/runner.py` | 生产级定时执行器：单项目多档位（`daily` / `monthly_xhs` / `auto`）、`flock` 并发锁、同日幂等回执、零费用 `--check` 预检、仅单发主理人的待审反馈提醒与失败告警 |
| `scripts/adaptive-brief-run` | 云端/本机 `systemd` 定时入口封装脚本 |
| `insightbot/adaptive_brief/adhoc.py` | 轻量单次取数引擎（默认纯数据接口零 DMXAPI），支持平台短名解析、单电商拆分（`jd`/`taobao`）、排序/时间窗/分页与 `--dry-run`/`--max-budget` 预算门禁 |
| `insightbot/adaptive_brief/social_fetch.py` | 完整多平台取数工具箱 CLI：`status`、`guide`、`catalog`、`search`、`item`、`account`、`raw`（覆盖 4 家 vendor 全量端点） |
| `insightbot/adaptive_brief/mcp_server.py` / `mcp_tools.py` / `mcp_auth.py` | `social-fetch-mcp` 双传输 MCP 服务端（`stdio` + 带 Bearer 鉴权与按 Key 预算护栏的 Streamable HTTP） |
| `insightbot/adaptive_brief/mcp_client.py` | 零依赖 Streamable-HTTP MCP 客户端，支持项目简报按 `collection.mode: mcp` 通过远程 `social-fetch-mcp` 取数并透传 `exclude_urls` |
| `scripts/social-fetch` | 可直接执行的 CLI 入口（支持软链接到 `~/.local/bin/social-fetch` 全局调用） |
| `skills/social-fetch/` | 显式触发型 Agent Skill（`allow_implicit_invocation: false`，防止未经确认产生预算消耗） |
| `insightbot/adaptive_brief/cli.py` | 命令行入口：`run`、`run-scheduled`、`mail-test`、`adhoc`、`connectors`、`poll-feedback`、`apply-feedback` |

## 可插拔取数插件与凭据

统一读取环境变量或本机 `chmod 600` 文件 `~/.config/automationhub/vendors.env`（不入 Git；支持把 `DMXAPI_KEY`、`JUSTONEAPI_TOKEN`、`TIKHUB_API_KEY`、`RNOTE_API_KEY`、`JZL_API_KEY` 全部汇总在同一个 `vendors.env` 中，方便跨机使用）：

| 插件名 | 短名 (`social-fetch`) | 覆盖范围 | 鉴权来源 | 缺 Key / 异常行为 |
|---|---|---|---|---|
| `web_search` | `web` | 公开网页检索与正文抽取（`social-fetch` 默认关闭） | `DMXAPI_KEY`（`vendors.env` 或 `dmxapi.env`） | 失败记入 `run_log.json`，不中断整轮 |
| `rss` | `rss` | 公开 RSS/Atom 源（零成本，需配合 `--rss-feeds`） | 无 | `feedparser` + stdlib XML 回退 |
| `justone_xhs` | `xhs` | 小红书 30 天声量、笔记详情与评论 | `JUSTONEAPI_TOKEN`（`vendors.env` 或 `~/.workbuddy/mcp.json`） | 失败自动尝试 `rnote_xhs` / `tikhub_social` 兜底 |
| `justone_douyin` | `douyin` | 抖音视频搜索、互动中位数与评论 | 同上 | 降级记入 `run_log.json` |
| `justone_wechat` | `wechat` | 微信公众号文章搜索（form-POST，参考 ¥0.80/次；省预算优先 `jzl`） | 同上 | 降级记入 `run_log.json` |
| `justone_bilibili` | `bili` | B 站视频搜索与播放统计 | 同上 | 降级记入 `run_log.json` |
| `justone_commerce` | `commerce` / `jd` / `taobao` | 京东与淘宝商品供给快照（支持单选平台） | 同上 | 降级记入 `run_log.json` |
| `justone_weibo` | `weibo` | 微博关键词检索与互动 | 同上 | 降级记入 `run_log.json` |
| `justone_zhihu` | `zhihu` | 知乎问答与文章检索 | 同上 | 降级记入 `run_log.json` |
| `justone_tiktok` | `tiktok` | TikTok 关键词视频检索 | 同上 | 降级记入 `run_log.json` |
| `justone_youtube` | `youtube` | YouTube 视频检索 | 同上 | 降级记入 `run_log.json` |
| `justone_reddit` | `reddit` | Reddit 帖子与讨论检索 | 同上 | 降级记入 `run_log.json` |
| `justone_twitter` | `twitter` | X / Twitter 推文检索 | 同上 | 降级记入 `run_log.json` |
| `justone_instagram` | `instagram` | Instagram 综合检索 | 同上 | 降级记入 `run_log.json` |
| `qiangua` | `qiangua` | 千瓜本地席位检测（深度结构指标请用 `qiangua-insights`） | 本地席位状态 | 过期或未装时透明 `skipped` |
| `tikhub_social` | `tikhub` | TikHub 小红书（`app_v2/search_notes`）与抖音（POST `fetch_general_search_v1`） | `TIKHUB_API_KEY` | 缺 Key 跳过；需实付余额 |
| `rnote_xhs` | `rnote` | Rnote 小红书备源（`X-API-Key`） | `RNOTE_API_KEY` | 缺 Key 跳过；上游 503 不计费且降级 |
| `jzl_wechat` | `jzl` | 大家啦/极致了微信检索（默认 `/fbmain/monitor/v3/kw_search`，含阅读/点赞/在看，参考 ~¥0.02/次） | `JZL_API_KEY`（可选 `JZL_VERIFY_CODE`） | 缺 Key 跳过 |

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

## 通过 `social-fetch-mcp` 执行采集（`collection.mode: mcp`）

项目 `profile.yaml` 默认 `collection.mode: local`（本机直调）；切到 `mcp` 后，`web_search` / `rss` / `qiangua` 仍在本地执行，其余付费社媒/电商连接器按平台分组经认证的 `social-fetch-mcp` 执行，自带按项目 Key 的日/次预算熔断、实际消耗记账与历史 URL 去重（`exclude_urls`）：

```yaml
collection:
  mode: mcp
  mcp:
    url: https://mika.wang/social-fetch-mcp/mcp
    token_env: SUNLIFE_MCP_TOKEN   # 存放在本机 ~/.config/automationhub/vendors.env（chmod 600）
    per_connector_max_budget: 2.5
    fallback_to_local: false       # 默认 false，避免绕过 MCP 预算熔断
```

也可在命令行临时覆盖模式：`python -m insightbot.adaptive_brief run --project sunlife --collection-mode mcp --dry-run --no-publish --no-poll`。

## 常用命令与验证

```bash
# 单元测试与语法检查
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m pytest -q tests/test_adaptive_brief.py tests/test_social_fetch_mcp.py -p no:cacheprovider
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m compileall -q insightbot/adaptive_brief

# 本地 Dry Run（不发邮件、不发布网页、不轮询 IMAP）
env -u PYTHONPATH PYTHONPATH=. /Users/mikawang/AutomationHub/.venv/bin/python -m insightbot.adaptive_brief run --project sunlife --dry-run --no-publish --no-poll

# 仅轮询邮件回复
env -u PYTHONPATH PYTHONPATH=. /Users/mikawang/AutomationHub/.venv/bin/python -m insightbot.adaptive_brief poll-feedback --project sunlife

# 0 费用检查：凭据状态与参考单价 / Agent 调用指引 / 4 家 vendor 端点目录
./scripts/social-fetch status
./scripts/social-fetch guide
./scripts/social-fetch catalog --platform xhs

# 可选：软链接到本机 PATH 与显式触发 Skill 目录
ln -sf "$(pwd)/scripts/social-fetch" ~/.local/bin/social-fetch
ln -sf "$(pwd)/skills/social-fetch" ~/.agents/skills/social-fetch

# 1) 多平台关键词检索（默认纯数据接口零 DMXAPI；建议先 --dry-run 核对预估费用）
social-fetch search "主题名称" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --dry-run
social-fetch search "主题名称" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --max-budget 2.0 -o ./tmp-evidence

# 2) 指定链接 / ID 深读全文与评论（自动识别平台，支持 --vendor rnote / jzl）
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" --dry-run
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" -o ./tmp-item

# 3) 指定品牌官号 / 达人主页与近期内容（不确定 ID 先 --find）
social-fetch account "品牌名" -p xhs --find
social-fetch account "<user_id>" -p xhs -o ./tmp-account
social-fetch account "公众号名" -p jzl -o ./tmp-wx-acct

# 4) 任意 vendor 端点直调（覆盖蒲公英 / 星图 / 视频号 / 热搜 / Amazon / Shopee / TikHub 全量）
social-fetch raw justone /api/weibo/hot-search/v1 --dry-run
social-fetch raw justone /api/weibo/hot-search/v1 -o ./tmp-hot

# 仅在显式需要时启用 DMXAPI（--with-web 追加网页检索，--synthesize 额外输出 brief.md 与 evidence.html）
social-fetch search "主题名称" -k "关键词1,关键词2" --with-web --synthesize

# 等价模块入口（向后兼容）
env -u PYTHONPATH PYTHONPATH=. python3 -m insightbot.adaptive_brief connectors
env -u PYTHONPATH PYTHONPATH=. python3 -m insightbot.adaptive_brief adhoc \
  --topic "主题名称" \
  --keywords "关键词1,关键词2" \
  --connectors "xhs,douyin,jzl"
```

## 定时运行与腾讯云部署

- **腾讯云正式方案（Sun Life）**：见 `docs/tencent_cloud_adaptive_brief_deploy.md` 与 `deploy/systemd/adaptive-brief@.{service,timer}`。采用单 `systemd.timer`（每日 `10:30` CST）+ `--edition auto`：常规日更仅跑免费 `web_search`（~¥0.09/期），每月第 1 个周一自动切换为 `monthly_xhs`（`web_search` + 经同机 `social-fetch-mcp` 的 `justone_xhs`）并替代当日日更。
- **Mac mini 一周团队试跑（2026-12-03 至 2026-12-09）**：已完成 7 期验证并卸载归档。
