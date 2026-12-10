---
name: social-fetch
description: 仅当用户明确点名 social-fetch（或 $social-fetch / /social-fetch），或明确授权调用付费社媒/电商数据接口（JustOneAPI / TikHub / Rnote / 大家啦极致了）时触发。普通营销调研、未点名工具、或仅需公开网页搜索/千瓜/免费资料时均不自动触发。用于通过本机 social-fetch CLI 执行带预算预估（--dry-run / --max-budget）的多平台关键词检索、单条链接深读与评论抓取、品牌官号/达人主页调研，以及 4 家 vendor 全量端点直调。
---

# social-fetch（付费社媒 / 电商多平台取数工具箱）

## 触发与预算门禁（必须先读）

1. **仅显式触发**：
   - 只有用户明确提到 `social-fetch` / `$social-fetch` / `/social-fetch`，或明确要求调用 JustOneAPI / TikHub / Rnote / 极致了等付费社媒/电商接口时才能调用。
   - Codex 侧通过 `agents/openai.yaml` 的 `policy.allow_implicit_invocation: false` 禁止隐式触发；其他 agent 必须遵守同样纪律，**不得在普通调研中擅自执行付费取数**。
2. **默认零 DMXAPI**：
   - 不要主动加 `--with-web` 或 `--synthesize`（除非用户明确要求用 DMXAPI 网页检索或 DMXAPI 综合）。Agent 自身已有检索和总结能力，只用 `social-fetch` 取纯平台数据。
3. **先预估再执行**：
   - 任何付费命令执行前，先跑 `--dry-run` 查看预估调用次数与上限费用（CNY），并按任务合理设置 `--max-budget <CNY>`。
   - 预估单次超 ¥3.00 或跨多平台批量翻页前，先向用户报预估费用并确认。
4. **安全与读者面边界**：
   - 凭据统一来自 `~/.config/automationhub/vendors.env`（`chmod 600`），严禁打印密钥明文或把它写进代码/日志/文档。
   - 外部检索词不得包含客户未公开预算、报价、SOW 或内部未定名单。
   - 对外交付物和客户分析只引用 `evidence.md` / `facts.json`；**严禁把 `run_log.json` 中的估算成本或原始接口错误贴进对外文稿**。

## 一、零费用探索命令（随时可先跑）

```bash
# 查看本机 18 个连接器凭据就绪状态、短名别名与参考单价（零费用）
social-fetch status

# 查看完整选源与预算规范（零费用）
social-fetch guide

# 离线查询 4 家 vendor 已验证端点与官方参考单价（支持 --vendor / --platform / -q，零费用）
social-fetch catalog --platform xhs
social-fetch catalog --vendor jzl
social-fetch catalog -q hot-search
```

## 二、选源与省预算决策树

| 调研需求 | 推荐命令 / 参数 | 参考单价 | 避坑要点 |
|---|---|---|---|
| **微信公众号搜索** | `search ... -p jzl`（优先） | ~¥0.02/次 | 比 `wechat`（JustOneAPI ¥0.80/次）便宜 40 倍，且自带阅读/点赞/在看数 |
| **小红书声量 + 正文 + 评论** | `search ... -p xhs` | 声量 ¥0.20 + 搜 ¥0.15 + 详情 ¥0.15 + 评论 ¥0.15 | 仅扫列表可加 `--no-detail --skip-volume`（仅 ¥0.15/词）；主源失败会自动回退 `rnote`/`tikhub` |
| **小红书低价轻量列表** | `search ... -p rnote` 或 `-p tikhub` | ~¥0.07/次 | 只看标题/摘要、不拉详情评论时最省 |
| **抖音 / B站 / 微博** | `search ... -p douyin,bili,weibo` | ¥0.10/次 | 支持 `--sort general\|latest\|popular`、`--days 7\|30`、`--page 2` |
| **知乎深度口碑** | `search ... -p zhihu` | ¥0.20/次 | 适合高客单价/专业决策类口碑 |
| **京东 / 淘宝供给快照** | `-p jd` / `-p taobao` / `-p commerce` | ¥0.15/平台/词 | 可单独只查 `jd` 或只查 `taobao`，不必两边都跑 |
| **海外社媒** | `-p tiktok,youtube,reddit,twitter,instagram` | ¥0.10/次 | 走 JustOneAPI 统一检索 |
| **指定链接深读 + 评论** | `social-fetch item "<url_or_id>"` | ¥0.10–0.30 | 自动识别平台；小红书可选 `--vendor rnote`，公众号指标可选 `--vendor jzl`；不需要评论加 `--no-comments` |
| **指定品牌官号 / 达人** | `social-fetch account "<target>" -p <plat>` | ¥0.05–0.30 | 不知 ID 时先加 `--find` 查 ID；只看档案加 `--no-posts`；公众号历史文章优先 `-p jzl`（¥0.05） |
| **全量高级端点（蒲公英/星图/视频号/热搜/Amazon/Shopee/TikHub 全量）** | `social-fetch catalog` → `social-fetch raw <vendor> <path>` | 见 catalog | 解锁 4 家 vendor 100% 端点；先 `--dry-run` 核对路径和参数 |

## 三、标准操作模板

```bash
# 1) 多平台关键词检索：先 dry-run 核预算，再带 --max-budget 落盘
social-fetch search "主题名" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --dry-run
social-fetch search "主题名" -k "关键词1,关键词2" -p xhs,douyin,jzl --days 30 --max-budget 2.0 -o ./tmp-evidence

# 2) 单条爆文 / 视频 / 公众号深读
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" --dry-run
social-fetch item "https://www.xiaohongshu.com/explore/<note_id>" -o ./tmp-item
social-fetch item "https://mp.weixin.qq.com/s/<id>" --vendor jzl -o ./tmp-wx

# 3) 官号 / 达人深挖（两步法：先 --find 拿 ID，再拉档案与作品）
social-fetch account "品牌名" -p xhs --find -o ./tmp-find
social-fetch account "<user_id>" -p xhs -o ./tmp-acct
social-fetch account "公众号名称" -p jzl -o ./tmp-wx-acct

# 4) 任意高级端点直调（例：微博热搜 / 蒲公英 / 星图 / TikHub）
social-fetch raw justone /api/weibo/hot-search/v1 --dry-run
social-fetch raw justone /api/weibo/hot-search/v1 -o ./tmp-hot
social-fetch raw justone /api/xiaohongshu-pgy/api/solar/kol/dataV3/dataSummary/v1 --param userId=<uid> --dry-run
```

## 四、消费产物与汇报方式

每次执行会在 `-o` 目录（默认 `./adhoc-runs/<timestamp>-<slug>/`）生成：
- `evidence.md`：优先读取，用于提炼洞察与引用原链接（带 `[F001]` 编号与结构化统计表）。
- `facts.json`：需要做数量统计、排序、去重或跨平台对比时读取。
- `raw.json`：`item` / `account` / `raw` 保留的原始响应，字段不够时按需钻取。
- `run_log.json`：核对每个连接器是 `ok` / `partial` / `failed` 及估算费用；向用户做**内部过程汇报**时可一句话交代“本次调用状态与估算费用”，但绝不混入对外交付文本。
