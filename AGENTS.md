# InsightBot Agent Notes

This project is Mika's marketing intelligence bot. Default communication with the user is Chinese; code, commands, paths, variables, and file names stay in English.

## Merge Authorization (hard gate)

`main` is the production branch, not an integration branch. A push to `main` runs `.github/workflows/deploy-production.yml`, which deploys to Tencent Cloud (`ubuntu@111.229.166.6:/home/ubuntu/marketing_bot`) and restarts `insightbot-web.service` and `insightbot-scheduler.service`.

**Merging a pull request into `main` is a production deployment.** It requires Mika's explicit authorization in the current conversation.

- Do not treat "commit this round", "push it", "next round", or "continue" as authorization to merge or deploy. Those authorize work on the branch, not on `main`.
- Authorized without asking: committing and pushing on a feature branch, opening a pull request, running local verification.
- Not authorized by default: merging to `main`, deploying, running the deploy workflow by hand, changing workflows or repository/environment settings.
- Development lines stay on their own branch (`feat/adaptive-brief-mvp` for the unified Adaptive Brief engine; legacy `codex/signal-desk` for older Signal Desk work). Nothing is shipped until Mika explicitly authorizes a merge.
- When Mika does ask to ship, say what the merge will deploy (which commit, which branch, what reaches production) before doing it.
- If a merge to `main` was already made without authorization, report it and offer to revert; do not keep going.

Rationale on record: on 2026-10-12 five PRs (`#15`–`#19`) were merged into `main` without authorization, each deploying production. Neither `signal_desk` nor `insightbot/adaptive_brief` is imported by production entry points (`scripts/app.py`, `insightbot/cli.py`), but "no runtime impact" is never equivalent to authorization.

## Current Production Shape

- Local main repo: `/Users/mikawang/Projects/InsightBot` (`main`)
- Local feature worktree: `/Users/mikawang/Projects/InsightBot-signal-desk` (`feat/adaptive-brief-mvp`)
- Production host: `ubuntu@111.229.166.6`
- Production path: `/home/ubuntu/marketing_bot`
- Production branch: `main`
- Verify the latest production commit live before and after each deployment; do not rely on a stale recorded hash.
- Production services:
  - `insightbot-web.service` runs Streamlit on port `8501`
  - `insightbot-scheduler.service` runs the scheduler
- Production runtime files such as `tasks.json`, `channels.json`, `config.content.json`, `config.secrets.json`, and `data/` may differ from local Git state. Do not overwrite them blindly.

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

Production can be deployed automatically through GitHub Actions:

- Workflow: `.github/workflows/deploy-production.yml`
- Docs: `docs/github_actions_production_deploy.md`
- The workflow must preserve runtime config files exactly like the manual deployment pattern below.
- If GitHub Environment `production` has no required reviewers, every push to `main` deploys automatically after tests pass.

Before updating Tencent Cloud production, always inspect the remote working tree:

```bash
ssh -i /Users/mikawang/.ssh/mika.pem ubuntu@111.229.166.6 \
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
git fetch origin
git reset --hard origin/main
cp /root/back-up/main-hotfix-$stamp/config.content.json /home/ubuntu/marketing_bot/config.content.json
systemctl restart insightbot-web.service
systemctl restart insightbot-scheduler.service
```

After deployment, verify:

```bash
systemctl is-active insightbot-web.service
systemctl is-active insightbot-scheduler.service
curl -I -s http://127.0.0.1:8501 | head -n 5
```

## Frontend & Channel Guardrails

- **Streamlit state scope (`scripts/app.py`)**: define cross-section display variables (e.g. `active_task_name`) immediately after task selection/state loading, before any conditional tab branch uses them. Test the exact affected workflow (such as `验证与调试 -> 立即刷新健康度 -> No Push Diagnosis`) on port `8502`, not just page load.
- **WeCom UTF-8 byte budget**: budget WeCom Markdown chunks strictly by `len(content.encode("utf-8"))` (not `len(content)`), reserving bytes for continuation hints such as `(2/2)`. Keep byte-size assertions (`<= WECOM_SOFT_LIMIT_BYTES`) in tests. When a push clips mid-sentence, inspect sent payload byte sizes before blaming the editorial pipeline.

## Adaptive Brief Engine Boundaries (`feat/adaptive-brief-mvp`)

Architecture, 11 pluggable connectors, and CLI reference live in `docs/adaptive_brief.md`. Hard rules for agents:

- **Zero reader-facing ops leakage**: rendered HTML emails and hosted read-only evidence pages (`https://mika.wang/<private-path>/briefs/*.html`) must never expose API cost estimates, connector error tables, internal `guidelines` breakdowns, `MVP`/round labels (`R4`), `profile_rev` strings, or verbatim raw search dumps. Keep ops telemetry strictly in local `run_log.json`.
- **Three-tier feedback authority**: only `trusted_editors` replies mutate `profile.yaml` (with `profile_rev` snapshot); `team_members` replies queue into `team_suggestions` (never auto-mutating Profile); external senders quarantine into `pending_feedback` without auto-reply.
- **Client & credential isolation**: project runtime state (`~/.local/state/insightbot-adaptive/`) and vendor keys (`~/.config/automationhub/vendors.env`, `vendor-accounts.txt`, `status-push.env`, `dmxapi.env`) are local-only `chmod 600` and never enter Git. Never leak unannounced client budgets, quotes, SOWs, or internal shortlists into external search queries or hosted static pages.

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

## Editorial Validation Rules

- Treat `max_selected_items` as an upper bound only. Do not backfill a section to 5 items if AI does not keep enough candidates.
- Stage 4 code validation is a protocol and safety gate, not an editorial gate. It should not use hard-coded topic rules to override AI's final content selection.
- Do not generate fallback insights such as `title + 需关注其对...影响`. That pattern caused production summaries to repeat clipped titles and produce meaningless analysis.
- Do not truncate titles before Stage 4 final AI editing. If the final title is too long or visibly clipped, ask AI to repair; if repair fails, drop it.
- `🤖 数智前沿` should keep AI, ecommerce search, platform product changes, content platform mechanisms, and practical marketing-facing AI use cases.
- `🤖 数智前沿` should reject generic platform/business-model essays such as "users are the product" unless they include a concrete product, algorithm, search, ecommerce, or platform mechanism change.
- `🤖 数智前沿` should reject hard-tech or infrastructure-only items such as chips, quantum, trusted communication, compute, and foundational security unless they clearly land in marketing, ecommerce, content, search, or platform usage.
- `📢 政策导向` requires both a policy/action signal and business relevance. Official-source items are not enough by themselves.
- `📢 政策导向` should keep rules that affect enterprises, brands, advertising, public relations, consumer rights, data security, AI tools, platform operations, city/commercial space, or brand reputation.
- `💡 营销行业` should reject pure tech expo, robotics, hard AI infrastructure, and broad governance items unless there is an explicit marketing, brand, consumer, ecommerce, content, campaign, or platform angle.

## Local Verification Commands

Adaptive Brief unit tests & compile check (`feat/adaptive-brief-mvp`):

```bash
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m pytest -q tests/test_adaptive_brief.py -p no:cacheprovider
env -u PYTHONPATH PYTHONPATH=. .venv-signal-desk/bin/python -m compileall -q insightbot/adaptive_brief
```

Production channel delivery, task runner, and compile checks:

```bash
pytest -q tests/test_channel_rendering.py tests/test_channels.py tests/test_task_runner.py
python -m compileall insightbot scripts
PYTHONPATH=. streamlit run scripts/app.py --server.headless true --server.port 8502
python -m insightbot.cli --task Daily_brief --dry-run
```

Verify active task IDs from `tasks.json` before running production CLI commands (currently `Daily_brief` on both local and `/home/ubuntu/marketing_bot`). Track RSS/source-layer timeouts or SSL errors separately from editorial pipeline failures.

## Git Hygiene

- The working tree may contain user edits. Do not revert unrelated changes.
- Prefer a temporary worktree when merging to `main` or `dev-editorial` while the main local worktree is dirty.
- Do not commit secrets. `channels.json`, `tasks.json`, `config.secrets.json`, and production runtime data are environment-specific.
