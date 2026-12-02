# InsightBot Agent Notes

This project is Mika's marketing intelligence bot. Default communication with the user is Chinese; code, commands, paths, variables, and file names stay in English.

## Merge Authorization (hard gate)

`main` is the production branch, not an integration branch. A push to `main` runs `.github/workflows/deploy-production.yml`, which deploys to Tencent Cloud (`ubuntu@111.229.166.6:/home/ubuntu/marketing_bot`) and restarts `insightbot-web.service` and `insightbot-scheduler.service`.

**Merging a pull request into `main` is a production deployment.** It requires Mika's explicit authorization in the current conversation.

- Do not treat "commit this round", "push it", "next round", or "continue" as authorization to merge or deploy. Those authorize work on the branch, not on `main`.
- Authorized without asking: committing and pushing on a feature branch, opening a pull request, running local verification.
- Not authorized by default: merging to `main`, deploying, running the deploy workflow by hand, changing workflows or repository/environment settings.
- Development lines stay on their own branch. Signal Desk work lives on `codex/signal-desk`; it is not shipped until Mika says to ship.
- When Mika does ask to ship, say what the merge will deploy (which commit, which branch, what reaches production) before doing it.
- If a merge to `main` was already made without authorization, report it and offer to revert; do not keep going.

Rationale on record: on 2026-10-12 five PRs (`#15`–`#19`) were merged into `main` without authorization, each one deploying production, after this branch had sat untouched since 2026-07-20. The Signal Desk line has no runtime relationship to the production app — the production entry points (`scripts/app.py`, `insightbot/cli.py`) never import `signal_desk` — but "no runtime impact" is not the same as "authorized".

## Current Production Shape

- Local repos: `/Users/mikawang/Projects/InsightBot` (main working repo) and branch worktrees such as `/Users/mikawang/Projects/InsightBot-pubdate`
- Production host: `ubuntu@111.229.166.6` (SSH key: `/Users/mikawang/.ssh/macmini_tencent`)
- Production path: `/home/ubuntu/marketing_bot` (Python `3.12.3`)
- Production branch: `main`
- Active AI model in production: `deepseek-v4.1-flash-1017` via `https://www.dmxapi.cn/v1/chat/completions`
- Verify the latest production commit live before and after each deployment; do not rely on a stale recorded hash.
- Production services:
  - `insightbot-web.service` runs Streamlit on `127.0.0.1:8501` behind `/insightbot/`
  - `insightbot-scheduler.service` runs the scheduler
- Production runtime files such as `tasks.json`, `channels.json`, `config.content.json`, `config.secrets.json`, and `data/` are environment-specific. Do not overwrite them blindly; note that `editorial_pipeline.py` ignores `config.content.json`'s `ai.system_prompt` and uses its built-in stage templates plus `tasks.json` `sections.<name>.prompt`.

## Tencent Cloud Gateway Readiness

InsightBot is moving toward the shared Tencent Cloud product gateway model. Current direct access to Streamlit on `8501` is a production reality, not the target product-readiness standard.

Before calling any future web deployment complete, verify these gateway-readiness rules:

- Public access should go through the shared gateway on `80/443`, not direct public app ports.
- The app must support a public path prefix such as `/insightbot/`; root `/` is reserved for the shared app index unless the gateway project changes that policy.
- Frontend/backend services should bind to `127.0.0.1` in production.
- Browser traffic must not default to `http(s)://<host>:8501` or any other internal app port.
- Health/config/debug endpoints should be reachable through the gateway path when exposed.
- Streamlit-specific routing, static assets, redirects, downloads, WebSocket behavior, and refresh under `/insightbot/` must be checked before gateway cutover.

Gateway readiness is not required for local UI iteration on `8502`, but it is required before treating the workbench as a polished product surface on Tencent Cloud.

## Safe Deployment Pattern

Production is deployed through GitHub Actions (`.github/workflows/deploy-production.yml`, see `docs/github_actions_production_deploy.md`):

- GitHub Environment `Production` enforces required reviewer approval (`mikacreative`) after tests pass.
- Preserve runtime config files (`config.content.json`, `tasks.json`, `channels.json`) around Git updates.

Before updating Tencent Cloud production, inspect the remote working tree:

```bash
ssh -i /Users/mikawang/.ssh/macmini_tencent ubuntu@111.229.166.6 \
  'sudo bash -lc "cd /home/ubuntu/marketing_bot && git branch --show-current && git rev-parse HEAD && git status --short"'
```

If production has runtime config changes, back up and restore those files around the Git update:

```bash
stamp=$(date +%Y%m%d-%H%M%S)
mkdir -p /root/back-up/main-hotfix-$stamp
cd /home/ubuntu/marketing_bot
cp config.content.json /root/back-up/main-hotfix-$stamp/config.content.json
cp -f tasks.json /root/back-up/main-hotfix-$stamp/tasks.json 2>/dev/null || true
cp -f channels.json /root/back-up/main-hotfix-$stamp/channels.json 2>/dev/null || true
git fetch origin && git reset --hard origin/main
cp /root/back-up/main-hotfix-$stamp/config.content.json /home/ubuntu/marketing_bot/config.content.json
systemctl restart insightbot-web.service insightbot-scheduler.service
```

After deployment, verify service status and the prefixed Streamlit health endpoint (expect HTTP `200`, matching `scripts/check_streamlit_health.sh`):

```bash
systemctl is-active insightbot-web.service
systemctl is-active insightbot-scheduler.service
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8501/insightbot/_stcore/health
```

## Frontend & WeCom Delivery Guardrails

- **Streamlit state scope**: define cross-section display variables (e.g., `active_task_name`) right after task/state loading before conditional tab branches use them, and verify interactive paths (such as `验证与调试 -> 立即刷新健康度`) after `scripts/app.py` edits.
- **WeCom UTF-8 byte budget**: WeCom App (`cgi-bin/message/send`) enforces a hard **2048 UTF-8 byte** limit per markdown message. Budget chunks by `len(content.encode("utf-8"))` against `WECOM_SOFT_LIMIT_BYTES = 1950` in `insightbot/channel_rendering.py`, reserve space for continuation hints such as `(2/2)`, assert `len(message.content.encode("utf-8")) <= WECOM_SOFT_LIMIT_BYTES`, and strip `utm_*` tracking parameters via `_normalize_result_url()`.
- When production delivery clips mid-sentence, inspect built payload UTF-8 byte length before suspecting the editorial prompt.

## Editorial AI Output Contract

- Do not let AI own final Markdown, source links, source names, or section headings in `insightbot/editorial_pipeline.py`.
- Do let AI own Stage 2/3/4 editorial judgment: global shortlist, section assignment, final keep/drop, final title, and final summary.
- Stage 2 global screening should ask AI only for minimal score lines:

```text
C001 | 0.90 | reason
```

- Treat low-score lines as rejected. The production path should ignore Stage 2 items below the configured minimum score, default `0.50`.
- Stage 3 section assignment should call AI first. Use `source_section_hints` / `source_category_hint` only as fallback when AI output is missing, unparsable, or names an invalid section. AI assignment output should stay minimal:

```text
C001 | section name | reason
```

- Stage 4 should let AI decide final keep/drop and generate final title + final summary. Code should not rank, hard-gate, truncate, or backfill editorial content after AI has made the final decision:

```text
C001 | KEEP | final title | final summary | reason
C002 | DROP | - | - | reason
```

- Code must map final links from original candidate IDs, never from AI text.
- Code must render Markdown via `_render_markdown()`.
- Code must reject invalid final protocol, empty fields, overlong fields, clearly truncated titles, and generic code-fallback-like summaries. If AI repair fails, drop the item or section rather than generating fallback copy.
- Keep JSON parsers only for compatibility tests or old utilities. New production editorial pipeline paths should not depend on AI returning valid JSON.

## Editorial Validation & Stage 1 Freshness Rules

- **Stage 1 freshness (`insightbot/article_freshness.py`)**: Skip search landing pages (`_is_search_landing_page`: `weixin.sogou.com/weixin`, `baidu.com/s`). Search candidates fail-closed on HTML publication date. RSS entries pre-prune `>24h` using timezone-aware RSS dates (`RFC 2822 -0000` as UTC, `struct_time` via `calendar.timegm`), fetch HTML when `<=24h` or missing RSS date (HTML overrides stale RSS), and fall back to a valid 24h RSS date only when HTML returns `None`.
- Treat `sections.<name>.max_items` (production `Daily_brief`: `4` / `4` / `3`) and `max_selected_items` as upper bounds only; never backfill sections.
- Treat `pipeline_config.max_total_items` (production `Daily_brief`: `8`) as an AI total-editor curation pass (`_curate_global_total_items()`), not deterministic code truncation.
- Stage 4 code validation is a protocol and safety gate, not an editorial gate. It should not use hard-coded topic rules to override AI's final content selection.
- Do not generate fallback insights such as `title + 需关注其对...影响`.
- Do not truncate titles or summaries deterministically; if Stage 4 output exceeds length bounds or is visibly clipped, ask AI to repair (`_repair_overlong_summary` / title repair) and drop if repair fails.
- `🤖 数智前沿` should keep AI, ecommerce search, platform product changes, content platform mechanisms, and practical marketing-facing AI use cases.
- `🤖 数智前沿` should reject generic platform/business-model essays such as "users are the product" unless they include a concrete product, algorithm, search, ecommerce, or platform mechanism change.
- `🤖 数智前沿` should reject hard-tech or infrastructure-only items such as chips, quantum, trusted communication, compute, and foundational security unless they clearly land in marketing, ecommerce, content, search, or platform usage.
- `📢 政策导向` requires both a policy/action signal and business relevance. Official-source items are not enough by themselves.
- `📢 政策导向` should keep rules that affect enterprises, brands, advertising, public relations, consumer rights, data security, AI tools, platform operations, city/commercial space, or brand reputation.
- `💡 营销行业` should reject pure tech expo, robotics, hard AI infrastructure, and broad governance items unless there is an explicit marketing, brand, consumer, ecommerce, content, campaign, or platform angle.

## Source Health Guardrail

- Do not treat upstream RSS/feed warnings (e.g., third-party SSL errors or `http://localhost:1200` timeouts/503s) as editorial pipeline failures; track and remediate source health separately.

## Local Verification Commands

Focused tests for channel delivery and task runner:

```bash
pytest -q tests/test_channel_rendering.py tests/test_channels.py tests/test_task_runner.py
```

Compile check after touching app or core modules:

```bash
python -m compileall insightbot scripts
```

Local console:

```bash
PYTHONPATH=. streamlit run scripts/app.py --server.headless true --server.port 8502
```

Local dry run:

```bash
python -m insightbot.cli --task Daily_brief --dry-run
```

Production dry run currently uses the production task id:

```bash
cd /home/ubuntu/marketing_bot
./.venv/bin/python -m insightbot.cli --task Daily_brief --dry-run
```

Both local and production currently use task id `Daily_brief`. If a task id changes, verify it from `tasks.json` before running CLI commands.

## Git Hygiene

- The working tree may contain user edits. Do not revert unrelated changes.
- Prefer a temporary worktree when preparing changes for `main` or feature branches while another local worktree is dirty.
- Do not commit secrets. `channels.json`, `tasks.json`, `config.secrets.json`, and production runtime data are environment-specific.
