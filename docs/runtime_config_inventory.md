# Runtime Config Inventory

Status: main production baseline
Date: 2026-12-02
Scope: local `dev` after syncing Tencent Cloud trusted production configs

This document records the current runtime configuration shape before restructuring. It is an inventory and cleanup plan only; it does not change runtime behavior.

## Current Runtime Files

| File | Git status | Current role | Notes |
| --- | --- | --- | --- |
| `tasks.json` | ignored | Task definitions and per-task source/section/pipeline settings | Current production truth for `Daily_brief`. |
| `channels.json` | ignored | Channel registry and delivery bindings | Current production channel points to `wecom_main`. |
| `config.content.json` | ignored runtime | Base runtime content config, including AI/settings and legacy source config | Environment-specific. Tracked examples now live under `config/examples/`. |
| `config.secrets.json` | ignored | Secrets and credentials | Must never be committed. |
| `config.local.content.json` | archived legacy | Old local-only content override | Moved to ignored `back-up/local-config-legacy-20260601-structure-cleanup/`. |
| `config.local.secrets.json` | archived legacy | Old local-only secrets override | Moved to ignored `back-up/local-config-legacy-20260601-structure-cleanup/`. |
| `config/examples/*.example.json` | tracked | Safe bootstrap examples | Canonical source for sample runtime config. |
| `.env.local` | ignored | Local environment overrides | Keep local-only. |
| `.env.example` / `.env.local.example` | tracked | Environment examples | Keep, but ensure they do not duplicate JSON examples unnecessarily. |

Local production config backup before sync:

- `back-up/local-config-before-prod-sync-20260601-132827/`

Tencent Cloud trusted config source:

- `/root/back-up/insightbot-trusted-configs/latest/`

## Current Trusted Production Task

The production runtime currently uses the root-level `tasks.json` task:

| Field | Value |
| --- | --- |
| Task id | `Daily_brief` |
| Name | `营销日报` |
| Enabled | `true` |
| Schedule | `10:00` |
| Channel | `wecom_main` |
| RSS sources | `29` |
| Search provider | `baidu` |
| Search queries | `2` |
| Sections | `💡 营销行业` (`max_items: 4`), `🤖 数智前沿` (`max_items: 4`), `📢 政策导向` (`max_items: 3`) |
| Global cap | `pipeline_config.max_total_items: 8` |
| AI model | `deepseek-v4.1-flash-1017` (`dmxapi.cn`) |

This production `tasks.json` is newer and more complete than the older local sample shape, so it should be treated as the current canonical runtime task config.

## How Config Is Read Today

Current entrypoints:

- `insightbot/paths.py` defines default paths for `config.content.json`, `config.secrets.json`, `tasks.json`, and `channels.json`.
- `MARKETING_BOT_DIR` can override the runtime directory.
- If `MARKETING_BOT_DIR` is unset, `default_bot_dir()` prefers the deployed production directory when configured; otherwise it falls back to the repo root.
- `insightbot/config.py::load_runtime_config()` loads runtime config in this order: `CONFIG_FILE`, split content/secrets files, legacy `config.json`, then environment overrides.
- `insightbot/config.py::load_tasks()` reads `tasks.json`.
- `insightbot/config.py::load_channels()` reads `channels.json`.
- `insightbot/config.py::load_tasks_config(task_id)` merges base runtime config with a normalized task definition.
- `insightbot/scheduler.py` loads tasks from `tasks.json`; if missing, it can migrate from old single-config mode.
- `insightbot/task_runner.py` and `insightbot/editorial_pipeline.py` prefer `sources` / `sections`, with compatibility fallbacks to `feeds`.
- `scripts/app.py` reads and writes task/channel settings through the same task config layer, but some variable names and UI labels still use old `feeds` terminology.

## Canonical vs Compatibility Paths

Canonical runtime shape:

- `tasks.json.tasks.<task_id>.sources.rss`
- `tasks.json.tasks.<task_id>.sources.search`
- `tasks.json.tasks.<task_id>.sections`
- `tasks.json.tasks.<task_id>.pipeline_config`
- `channels.json.channels`
- `config.content.json.ai`
- `config.content.json.settings`
- `config.secrets.json` for credentials

Compatibility paths still present:

- `feeds` is still generated as a temporary compatibility structure.
- `config.content.json.feeds` and `config.content.json.search` still exist as legacy/base config paths.
- `CONFIG_FILE` and legacy `config.json` are still supported.
- The scheduler migration path still exists for first boot when `tasks.json` is absent.

Current risks:

- `config.content.json` is gitignored runtime config; `config/examples/config.content.example.json` is the tracked template, and production runtime content lives only on the server. Note that `editorial_pipeline.py` ignores `ai.system_prompt` in `config.content.json` and uses its built-in stage templates plus per-section `sections.<name>.prompt` in `tasks.json`.
- `config.local.*` and root runtime JSON files duplicate some concerns.
- Documentation still contains mixed old/new config language.
- UI/debug code still exposes some `feeds` terminology even though `sources` / `sections` are canonical.
- Task id casing is inconsistent across old local examples and production (`daily_brief` vs `Daily_brief`).

## Recommended Target Layout

Keep root runtime paths for now, because production and code already expect them:

```text
tasks.json
channels.json
config.content.json
config.secrets.json
```

Tracked examples now live in:

```text
config/
  examples/
    tasks.example.json
    channels.example.json
    config.content.example.json
    config.secrets.example.json
  README.md
```

Responsibilities:

- Root JSON files are runtime-only and environment-specific.
- `config/examples/` contains safe, tracked examples.
- `docs/` explains the runtime model, not environment-specific values.
- Cloud trusted snapshots remain under `/root/back-up/insightbot-trusted-configs/`.
- Local backup snapshots remain under ignored `back-up/`.

## Cleanup Phases

1. Inventory only: document the current state and avoid changing behavior.
2. Add examples: move safe sample configs into `config/examples/` and update docs. Done on local `dev`.
3. Make `config.content.json` runtime-only: add it to `.gitignore`, preserve a safe example, and remove tracked runtime drift. Done on local `dev`.
4. Normalize task id policy: decide whether production remains `Daily_brief` or migrates to `daily_brief`, then document or implement aliases.
5. Retire legacy wording: migrate UI/debug/docs from `feeds` terminology to `sources` / `sections`.
6. Reduce compatibility paths only after production and local dev both run cleanly on canonical config.
7. Cloud production was migrated to `/home/ubuntu/marketing_bot`; keep `/root/marketing_bot` only as a temporary cold backup if present.

## Guardrails

- Do not commit `config.secrets.json`, `.env.local`, or backup snapshots.
- Do not overwrite production runtime configs from local files without first backing up `/root/back-up/insightbot-trusted-configs/latest/`.
- Do not reset the cloud worktree without restoring trusted runtime configs afterward.
- Keep `config.content.json` ignored as sensitive runtime state and track non-sensitive defaults only in `config/examples/config.content.example.json`.
- Keep formal product docs clean; cleanup logs and migration notes belong in docs like this one or in worklogs.
