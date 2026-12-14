# InsightBot Adaptive Brief 腾讯云上线与运维手册

本文档面向腾讯云生产主机（`ubuntu@111.229.166.6`），采用**方案 A（独立工作目录 + systemd timer）**上线 `adaptive_brief`（首个正式项目：`sunlife`），完全不触碰 `/home/ubuntu/marketing_bot`（`main` 分支）及其 `insightbot-web.service` / `insightbot-scheduler.service`。

---

## 1. 运行形态与成本口径（Sun Life 正式版）

- **单 timer + `--edition auto`**：每日 `10:30`（Asia/Shanghai）由 `adaptive-brief@sunlife.timer` 触发一次：
  - **常规日更（`daily`）**：仅运行免费主源 `web_search`（DMXAPI `deepseek-search/fetch` + `deepseek-v4.1-flash`），强制关闭所有付费社媒，单期 ~¥0.09（~29 期/月 ≈ ¥2.6）。
  - **月度小红书专题（`monthly_xhs`，每月第 1 个周一替代当日日更）**：仅运行 `web_search` + `justone_xhs`（经同机 `http://127.0.0.1:8765/social-fetch-mcp/mcp` 走独立项目 Token 与预算硬熔断，单次上限 ¥2.50，实耗 ~¥1.5–¥2.0）。
- **同日幂等与防重**：`runner.py` 持有项目级 `flock` 与同日回执（`receipts/latest.json`），确保每月首周一发完小红书专题后绝不会重复触发当日日更；异常与待审反馈均**仅单发主理人**，绝不抄送团队。
- **本机只读页发布**：直接原子写入 `/home/ubuntu/automation-status/briefs/<token>.html`（经现有 Nginx `/ops-.../briefs/` 暴露 HTTPS），不再跨网 SSH。

---

## 2. 云端代码与 Python 依赖初始化

```bash
# 在腾讯云（ubuntu@111.229.166.6）执行
git clone -b feat/adaptive-brief-mvp git@github.com:mikacreative/InsightBot.git /home/ubuntu/insightbot-adaptive
# 若云端未配 GitHub SSH key，可改用 HTTPS 或从开发机 rsync/git bundle 推送至 /home/ubuntu/insightbot-adaptive

# 为复用 venv 补齐 PyYAML（或新建 /home/ubuntu/insightbot-adaptive/.venv）
/home/ubuntu/marketing_bot/.venv/bin/pip install "PyYAML>=6.0"
/home/ubuntu/marketing_bot/.venv/bin/python -c "import yaml; print(yaml.__version__)"
```

> 可选统一：将 `/etc/systemd/system/social-fetch-mcp.service` 的 `WorkingDirectory` 与 `PYTHONPATH` 从旧拷贝 `/home/ubuntu/social-fetch-mcp` 切至 `/home/ubuntu/insightbot-adaptive`，执行 `sudo systemctl daemon-reload && sudo systemctl restart social-fetch-mcp.service`，再验证 `curl -s http://127.0.0.1:8765/social-fetch-mcp/healthz`。

---

## 3. 云端凭据与只读发布配置（全部 `chmod 600`，严禁入 Git）

### 3.1 国内直连邮箱 `~/.config/automationhub/mailer.env`

初期使用 Foxmail（长期切腾讯企业邮专用通知账号时仅替换本文件，零代码改动）：

```dotenv
# ~/.config/automationhub/mailer.env (chmod 600)
# 初期：Foxmail / QQ 邮箱授权码
MAILER_USER=wyq030303@foxmail.com
MAILER_PASSWORD=<foxmail_auth_code>
MAILER_SMTP_HOST=smtp.qq.com
MAILER_SMTP_PORT=465
MAILER_SMTP_SECURITY=ssl
MAILER_IMAP_HOST=imap.qq.com
MAILER_IMAP_PORT=993

# 长期切换为腾讯企业邮专用账号示例：
# MAILER_USER=insightbot@yggbi.com
# MAILER_PASSWORD=<exmail_client_password>
# MAILER_SMTP_HOST=smtp.exmail.qq.com
# MAILER_SMTP_PORT=465
# MAILER_SMTP_SECURITY=ssl
# MAILER_IMAP_HOST=imap.exmail.qq.com
# MAILER_IMAP_PORT=993
```

### 3.2 本机只读静态发布 `~/.config/automationhub/status-push.env`

```dotenv
# ~/.config/automationhub/status-push.env (chmod 600)
STATUS_PUSH_MODE=local
STATUS_PUSH_LOCAL_DIR=/home/ubuntu/automation-status
STATUS_PUSH_PATH=/ops-9e314efbedfa4f27b989f9c50b0f850d
BRIEF_PUBLIC_ORIGIN=https://mika.wang
```

### 3.3 Sun Life 月度小红书专属 MCP Key

在腾讯云生成独立限额 Token（普通 `user` 权限，不含 `social_fetch_raw`）：

```bash
cd /home/ubuntu/insightbot-adaptive
./scripts/social-fetch-mcp keygen --name sunlife-monthly --role user --daily-budget 3.0 --per-call-budget 2.5
# 将输出的一次性明文 token 写入 ~/.config/automationhub/vendors.env：
# SUNLIFE_MCP_TOKEN=sf_<generated_token>
chmod 600 ~/.config/automationhub/*.env
```

---

## 4. 迁移历史记忆与落盘正式 `profile.yaml`

### 4.1 从 Mac mini 迁移 `memory.json` 与 `revisions/`

```bash
# 在 Mac mini 执行（确保首期周/日更直接继承试跑 12 条去重切片与反馈历史）
ssh -i ~/.ssh/macmini_tencent ubuntu@111.229.166.6 \
  'mkdir -p ~/.local/state/insightbot-adaptive/projects/sunlife'
scp -i ~/.ssh/macmini_tencent -r \
  ~/.local/state/insightbot-adaptive/projects/sunlife/memory.json \
  ~/.local/state/insightbot-adaptive/projects/sunlife/revisions \
  ubuntu@111.229.166.6:~/.local/state/insightbot-adaptive/projects/sunlife/
```

### 4.2 Sun Life 正式版 `profile.yaml`

落盘至 `~/.local/state/insightbot-adaptive/projects/sunlife/profile.yaml`（去掉 `【测试】`、砍掉抖音/B站/千瓜、启用 `daily` + 每月首周一 `monthly_xhs`）：

```yaml
project_id: sunlife
display_name: Sun Life 香港永明金融
updated_at: '2026-12-14T18:00:00+08:00'
profile_rev: 20261214-01
default_edition: daily
schedule:
  default_edition: daily
  monthly_first_monday_edition: monthly_xhs
semantic:
  brand: Sun Life 香港永明金融
  market: 香港及中国内地赴港（MCV）高净值与中产家庭
  stage: 2027 品牌焕新与扎根香港 135 周年筹备期 · 小红书内容与口碑运营启动期
  competitors:
    - 友邦 AIA
    - 保诚 Prudential
    - 宏利 Manulife
    - 万通 YF Life
    - 富卫 FWD
  core_questions:
    - 香港主要险企（友邦、保诚、宏利、富卫、万通）近期在内地/香港的品牌传播、文体赞助、代言人与周年活动有什么新动作？
    - 内地家庭在小红书上讨论港险、永明及头部竞品时，真实提问、犹豫卡点与比较维度集中在哪些具体问题（如分红实现率、理赔、教育/传承）？
    - 香港保险业监管、跨境财富与储蓄分红产品近期有哪些影响传播口径的公开新变化？
  boundaries:
    - 只使用公开可核查信息源，不引用未核实收益数字或排名
    - 内容不拉踩竞品，聚焦可对照的公开事实与传播启示
    - 严格区分『原文/数据事实』与『对永明的策略推论』
    - 只读网页不含客户未公开预算、报价或内部未定方案
procedural:
  max_findings: 2
  tone: 直接、克制、重证据；给鲜明判断，不写套话与空泛建议
  guidelines:
    - id: G6
      rule: 选题维度拓宽：不再以香港在地活动为主轴，须覆盖中国大陆整体营销策略视角——竞品 campaign 打法、目标人群（高净值/中产/MCV 家庭）变化、社媒与消费趋势、可捕捉的机会点；香港本地活动仅作为其中一类场景证据。
      source: feedback
      updated_at: '2026-12-02'
    - id: G7
      rule: 洞察叙事结构固定为三段：先客观陈述来源品牌（如 AIA、保诚）做了什么与亮点机制，再单列“对永明的启示”落到具体项目/选题；禁止以“永明 vs 竞品”对比表作为叙事主线或呈现起点。
      source: feedback
      updated_at: '2026-12-02'
    - id: G8
      rule: 呈现降密：每条洞察配 1 张图或图表（时间线、机会矩阵、人群画像、场景图等），正文以短句+要点呈现，避免大段密集文字。
      source: feedback
      updated_at: '2026-12-02'
    - id: G9
      rule: 不重复已充分报道的旧闻（陈奕迅代言、GN16 生效等），除非出现新增事实、新数据或新传播角度，并明确标注新增点。
      source: feedback
      updated_at: '2026-12-02'
    - id: G10
      rule: 评论区原声优先保留原始措辞与场景，区分真实买家/参与者与营销号水军，不把单一评论上升为普遍结论；本阶段不产出分红实现率表或保单横向对比，篇幅让给趋势、人群与机会议题。
      source: feedback
      updated_at: '2026-12-02'
collection:
  mode: local
  mcp:
    url: http://127.0.0.1:8765/social-fetch-mcp/mcp
    token_env: SUNLIFE_MCP_TOKEN
    per_connector_max_budget: 2.5
    fallback_to_local: false
connectors:
  web_search:
    enabled: true
    max_queries: 5
    max_fetches: 2
    queries:
      - 香港保险 品牌 中国大陆 市场营销 策略 2026 2027
      - 友邦 保诚 宏利 富卫 万通 中国内地 品牌 campaign 人群 2026
      - 高净值 中产 家庭 财富传承 保险 消费 趋势 2026 中国
      - 大湾区 金融 保险 品牌 社媒 营销 趋势 小红书 2026
      - 香港保险 MCV 内地 客户 需求 变化 2026
  justone_xhs:
    enabled: false
    max_search_calls: 3
    max_detail_calls: 3
    max_comment_calls: 4
    keywords:
      - 港险 家庭 配置 怎么选
      - 高净值 家庭 财富 传承 规划
      - 香港保险 内地 客户 体验
      - 永明 135周年 香港
    time_filter: ONE_MONTH
editions:
  daily:
    edition_title: 市场与策略简报
    subject_prefix: Sun Life · 市场与策略简报
    window_label: 近 14 天公开行业与竞品动态
    collection_mode: local
    connectors_only:
      - web_search
    edition_focus: 常规日更版：聚焦公开行业、竞品营销动作、内地人群消费与监管趋势，保持高信息密度与低重复。
  monthly_xhs:
    edition_title: 小红书月度专题
    subject_prefix: Sun Life · 小红书月度专题
    window_label: 近 30 天小红书真实用户讨论与行业对照
    collection_mode: mcp
    connectors_only:
      - web_search
      - justone_xhs
    edition_focus: 月度小红书专题（替代当日日更）：以小红书真实用户提问、犹豫卡点、评论区原声与内容选题机会为主线，结合行业公开动态给出对 Sun Life 的具体内容与传播启示。
delivery:
  recipient: mika.wang@yggbi.com
  trusted_editors:
    - mika.wang@yggbi.com
  publish_readonly_web: true
  subject_prefix: Sun Life · 市场与策略简报
  cc:
    - annie.shen@yggbi.com
    - tina.meng@yggbi.com
    - tanya.xiong@yggbi.com
  team_members:
    - annie.shen@yggbi.com
    - tina.meng@yggbi.com
    - tanya.xiong@yggbi.com
  window_label: 近 14 天公开行业与竞品动态
```

---

## 5. 上线前四步验收（全绿再开 timer）

```bash
cd /home/ubuntu/insightbot-adaptive

# 1. 零费用预检（同时验证 daily 与 monthly_xhs 两个档位）
./scripts/adaptive-brief-run --project sunlife --edition daily --check
./scripts/adaptive-brief-run --project sunlife --edition monthly_xhs --check

# 2. 国内直连邮箱 SMTP 发信 + 有界 IMAP SINCE 验收
PYTHONPATH=. /home/ubuntu/marketing_bot/.venv/bin/python -m insightbot.adaptive_brief \
  mail-test --to mika.wang@yggbi.com

# 3. 日更免费版干跑（不发邮件，但验证本机写入只读页与公网 HTTPS 200）
./scripts/adaptive-brief-run --project sunlife --edition daily --dry-run

# 4. 安装并启用 systemd timer
sudo cp deploy/systemd/adaptive-brief@.service deploy/systemd/adaptive-brief@.timer /etc/systemd/system/
sudo systemctl daemon-reload
systemd-analyze calendar "*-*-* 10:30:00 Asia/Shanghai"
sudo systemctl enable --now adaptive-brief@sunlife.timer
systemctl list-timers --all | grep adaptive-brief
```

---

## 6. 日常运维与回滚

- **查看运行日志**：`journalctl -u adaptive-brief@sunlife.service -n 100 --no-pager`
- **查看最新回执**：`cat ~/.local/state/insightbot-adaptive/projects/sunlife/receipts/latest.json`
- **手动强制补跑指定档位**：`./scripts/adaptive-brief-run --project sunlife --edition monthly_xhs --force`
- **紧急暂停定时推送**：`sudo systemctl disable --now adaptive-brief@sunlife.timer`
- **未来扩展第 2 个客户**：在 `~/.local/state/insightbot-adaptive/projects/<client_id>/profile.yaml` 放入配置，执行 `sudo systemctl enable --now adaptive-brief@<client_id>.timer` 即可。
