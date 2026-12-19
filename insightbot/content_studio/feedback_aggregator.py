"""Weekly silent autonomous feedback aggregator & on-demand Day-30 curation report.

Design principles:
1. High-threshold conservative auto-activation for `learned_editorial_prefs.md`:
   - Requires >= 5 total `draft_refined` events in the window (default 30 days)
   - Requires at least 1 normalized editorial preference theme appearing >= 3 times
     across >= 2 distinct notes (`note_key`).
   - Hard cap: <= 6 concise rules (<= 40 Chinese chars each), lint-checked against the
     18-rule brand/compliance linter (any RED rule is dropped fail-safely).
   - Previous revision is saved to `revisions/` before atomic replacement.
2. Bounded upstream source engagement weights (`source_engagement_weights.json`):
   - Multipliers clamped strictly to [0.70, 1.40] with explicit `exploration_floor: 0.20`
     to prevent echo chambers.
3. On-demand 1-page Markdown report (`--monthly-report`) for Day-30 human curation:
   - Surfaces Top 3 organic high-save golden candidates (with ready-to-paste YAML snippets),
     Bottom 2 suspected-boost/low-save warnings, Top 5 refine requests, Top 5 seatbelt rules,
     and upstream source cold/hot leaderboard.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable

from .kb_loader import resolve_studio_state_dir
from .linters import get_linter
from .telemetry import TelemetryStore
from .tenants import TenantConfig, TenantRegistry
from .workflows import call_studio_llm

_CST = timezone(timedelta(hours=8))

MIN_TOTAL_REFINE_EVENTS = 5
MIN_CLUSTER_COUNT = 3
MIN_DISTINCT_NOTES = 2
MAX_LEARNED_RULES = 6
MAX_RULE_CHARS = 40
WEIGHT_MIN = 0.70
WEIGHT_MAX = 1.40
EXPLORATION_FLOOR = 0.20

# Deterministic coarse theme matchers for high-threshold clustering before optional LLM distillation
_REFINE_THEME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tone_colloquial", re.compile(r"(?:口语|自然|松弛|聊天|像人|太书面|太像科普|说教|端着|官方味|公关味)")),
    ("shorten_tighten", re.compile(r"(?:短一点|精简|太长|废话|啰嗦|删减|压缩|字数少|简洁|干练|紧凑)")),
    ("restraint_anti_sales", re.compile(r"(?:克制|别太硬|推销|广告味|软一点|营销感|点到即止|不焦虑|反焦虑)")),
    ("concrete_scene", re.compile(r"(?:例子|案例|场景|具体|生活化|细节|画面|代入感|真实)")),
    ("hook_opening", re.compile(r"(?:开头|钩子|第一句|悬念|矛盾|冲突|抓人|标题)")),
    ("ending_question", re.compile(r"(?:结尾|收口|互动|问句|留白|尾卡)")),
    ("de_jargon", re.compile(r"(?:术语|太硬|晦涩|大白话|通俗|精算|太专业|解释清楚)")),
    ("structure_clarity", re.compile(r"(?:结构|层次|逻辑|重点|清单|要点|拆开|条理)")),
)

_THEME_DEFAULT_LABELS: dict[str, str] = {
    "tone_colloquial": "语气更松弛口语化，少用书面科普腔与说教感",
    "shorten_tighten": "单页上屏文字再精简紧凑，删除铺垫废话",
    "restraint_anti_sales": "保持克制与点到即止，避免硬推销和制造焦虑",
    "concrete_scene": "多用贴近 35–55 岁家庭的真实生活场景与具体细节",
    "hook_opening": "开头直接抛反常识真问题或具体矛盾，少写慢热引言",
    "ending_question": "结尾保持克制留白，用自然轻问句收口",
    "de_jargon": "专业概念用内行大白话讲透，减少生硬金融术语",
    "structure_clarity": "强化递进结构与重点区分，让每页只讲清一个核心点",
}


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path


def _classify_refine_instruction(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    for theme_id, pattern in _REFINE_THEME_PATTERNS:
        if pattern.search(cleaned):
            return theme_id
    # Fallback normalized key for identical/near-identical short requests
    norm = re.sub(r"[\s，。！？；：、,.!?;:\"'“”‘’()（）\[\]【】]", "", cleaned.lower())
    return f"raw:{norm[:24]}" if len(norm) >= 4 else ""


def cluster_refine_events(refine_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cluster refine instructions deterministically and return recurring themes meeting strict thresholds."""
    counts: Counter[str] = Counter()
    notes_by_theme: dict[str, set[str]] = defaultdict(set)
    samples_by_theme: dict[str, list[str]] = defaultdict(list)

    for ev in refine_events:
        instr = str(ev.get("instruction") or "").strip()
        if not instr:
            continue
        # Ignore internal automated seatbelt-fix prompts
        if instr.startswith("请仅修正以下合规表达"):
            continue
        theme = _classify_refine_instruction(instr)
        if not theme:
            continue
        counts[theme] += 1
        nk = str(ev.get("note_key") or "").strip()
        if nk:
            notes_by_theme[theme].add(nk)
        if len(samples_by_theme[theme]) < 5 and instr not in samples_by_theme[theme]:
            samples_by_theme[theme].append(instr)

    qualified: list[dict[str, Any]] = []
    for theme, cnt in counts.most_common():
        distinct_notes = len(notes_by_theme[theme])
        if cnt >= MIN_CLUSTER_COUNT and distinct_notes >= MIN_DISTINCT_NOTES:
            qualified.append(
                {
                    "theme": theme,
                    "count": cnt,
                    "distinct_notes": distinct_notes,
                    "samples": samples_by_theme[theme],
                    "default_rule": _THEME_DEFAULT_LABELS.get(theme, samples_by_theme[theme][0][:MAX_RULE_CHARS]),
                }
            )
    return qualified


def _extract_distilled_rules(raw_md: str) -> list[str]:
    rules: list[str] = []
    for line in (raw_md or "").splitlines():
        s = line.strip()
        m = re.match(r"^(?:[-*•]|\d+[.)、])\s*(.+)$", s)
        if not m:
            continue
        rule = re.sub(r"^\*\*|\*\*$", "", m.group(1).strip()).strip()
        rule = rule.rstrip("。；;")
        if not rule:
            continue
        if len(rule) > MAX_RULE_CHARS:
            rule = rule[:MAX_RULE_CHARS].rstrip("，、 ")
        if rule not in rules:
            rules.append(rule)
        if len(rules) >= MAX_LEARNED_RULES:
            break
    return rules


def _lint_safe_rules(tenant: TenantConfig, rules: list[str]) -> list[str]:
    linter = get_linter(tenant.linter_name)
    facts_path = tenant.kb_dir / "01_brand_facts_verified.md"
    facts_text = facts_path.read_text(encoding="utf-8", errors="replace") if facts_path.is_file() else ""
    safe: list[str] = []
    for r in rules:
        report = linter(r, verified_kb_text=facts_text)
        if report.verdict == "RED":
            continue
        safe.append(r)
        if len(safe) >= MAX_LEARNED_RULES:
            break
    return safe


def compute_source_engagement_weights(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute bounded [0.70, 1.40] engagement multipliers per source from recent telemetry."""
    pick_counts: Counter[str] = Counter()
    mine_counts: Counter[str] = Counter()
    adopt_counts: Counter[str] = Counter()
    source_meta: dict[str, dict[str, str]] = {}

    for ev in events:
        etype = str(ev.get("event") or "").strip()
        if etype not in {"seed_picked", "deep_source_mined", "copy_adopted"}:
            continue
        sname = str(ev.get("source_name") or "").strip()
        sid = str(ev.get("source_id") or "").strip()
        key = sname or sid
        if not key:
            continue
        source_meta.setdefault(
            key,
            {
                "source_name": sname or key,
                "source_id": sid,
                "source_kind": str(ev.get("source_kind") or "").strip(),
            },
        )
        if etype == "seed_picked":
            pick_counts[key] += 1
        elif etype == "deep_source_mined":
            mine_counts[key] += 1
        elif etype == "copy_adopted":
            adopt_counts[key] += 1

    all_keys = sorted(source_meta.keys())
    if not all_keys:
        return {
            "schema_version": "1.0",
            "updated_at": datetime.now(_CST).isoformat(timespec="seconds"),
            "exploration_floor": EXPLORATION_FLOOR,
            "weight_bounds": [WEIGHT_MIN, WEIGHT_MAX],
            "weights": {},
            "sources": [],
        }

    raw_scores: dict[str, float] = {}
    for k in all_keys:
        raw_scores[k] = pick_counts[k] * 1.0 + mine_counts[k] * 1.5 + adopt_counts[k] * 2.0
    avg_score = sum(raw_scores.values()) / max(len(raw_scores), 1)

    weights_map: dict[str, float] = {}
    source_rows: list[dict[str, Any]] = []
    for k in all_keys:
        score = raw_scores[k]
        # Smooth centered scaling around 1.0, strictly clamped to [0.70, 1.40]
        if avg_score <= 0:
            mult = 1.0
        else:
            delta = ((score - avg_score) / max(avg_score, 1.0)) * 0.25
            mult = round(max(WEIGHT_MIN, min(WEIGHT_MAX, 1.0 + delta)), 2)
        weights_map[k] = mult
        meta = source_meta[k]
        source_rows.append(
            {
                "source_name": meta["source_name"],
                "source_id": meta["source_id"],
                "source_kind": meta["source_kind"],
                "picks": pick_counts[k],
                "mines": mine_counts[k],
                "adopts": adopt_counts[k],
                "score": round(score, 2),
                "weight": mult,
            }
        )
    source_rows.sort(key=lambda r: (-r["score"], r["source_name"]))
    return {
        "schema_version": "1.0",
        "updated_at": datetime.now(_CST).isoformat(timespec="seconds"),
        "exploration_floor": EXPLORATION_FLOOR,
        "weight_bounds": [WEIGHT_MIN, WEIGHT_MAX],
        "weights": weights_map,
        "sources": source_rows,
    }


def run_weekly_aggregation(
    tenant: TenantConfig,
    *,
    telemetry_store: TelemetryStore | None = None,
    state_dir: Path | None = None,
    llm_caller: Callable[..., tuple[str, dict[str, Any]]] | None = None,
    days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run weekly silent aggregation: conservative learned_editorial_prefs.md + bounded source weights."""
    store = telemetry_store or TelemetryStore()
    events = store.read_recent_events(days=days, tenant_id=tenant.tenant_id, now=now)
    ref_ts = (now or datetime.now(_CST)).strftime("%Y%m%d-%H%M%S")

    result: dict[str, Any] = {
        "tenant_id": tenant.tenant_id,
        "events_scanned": len(events),
        "prefs_updated": False,
        "prefs_reason": "",
        "rules_count": 0,
        "weights_updated": False,
        "weights_path": "",
    }

    # --- A. Conservative learned_editorial_prefs.md ---
    refine_events = [
        e
        for e in events
        if e.get("event") == "draft_refined"
        and not str(e.get("instruction") or "").startswith("请仅修正以下合规表达")
    ]
    qualified_clusters = cluster_refine_events(refine_events)

    if len(refine_events) < MIN_TOTAL_REFINE_EVENTS:
        result["prefs_reason"] = f"insufficient_total_refine_events ({len(refine_events)} < {MIN_TOTAL_REFINE_EVENTS})"
    elif not qualified_clusters:
        result["prefs_reason"] = "no_recurring_theme_met_threshold"
    else:
        caller = llm_caller or call_studio_llm
        candidate_rules: list[str] = []
        try:
            summary_lines = [
                f"- 主题 `{c['theme']}`（出现 {c['count']} 次，跨 {c['distinct_notes']} 篇笔记）：示例 {c['samples']}"
                for c in qualified_clusters[:MAX_LEARNED_RULES]
            ]
            prompt = (
                "请将以下团队近期反复出现的编辑微调需求，提炼为最多 6 条极其克制的纯文字写作偏好规则：\n"
                + "\n".join(summary_lines)
                + "\n\n要求：\n"
                "- 每条用 `- ` 开头，严格 ≤40 汉字；\n"
                "- 只涉及语气、节奏、结构、场景感，绝不涉及设计/配色/排版；\n"
                "- 绝不修改品牌事实、历史年份、评级主体或 18 条合规红线。"
            )
            sys_prompt = "你是资深的中文家庭财富刊物总编助理，只输出精炼的 Markdown 列表规则。"
            raw_md, _ = caller(
                sys_prompt,
                prompt,
                model=tenant.default_model,
                max_output_tokens=600,
                temperature=0.2,
            )
            candidate_rules = _extract_distilled_rules(raw_md)
        except Exception:
            candidate_rules = []

        if not candidate_rules:
            candidate_rules = [c["default_rule"] for c in qualified_clusters[:MAX_LEARNED_RULES]]

        safe_rules = _lint_safe_rules(tenant, candidate_rules)
        if not safe_rules:
            result["prefs_reason"] = "all_candidate_rules_blocked_by_linter"
        else:
            tenant_state = resolve_studio_state_dir(tenant, state_dir)
            prefs_path = tenant_state / "learned_editorial_prefs.md"
            if prefs_path.is_file():
                rev_dir = tenant_state / "revisions"
                rev_dir.mkdir(parents=True, exist_ok=True)
                rev_path = rev_dir / f"learned_editorial_prefs_{ref_ts}.md"
                rev_path.write_text(prefs_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                os.chmod(rev_path, 0o600)

            content = "\n".join(
                [
                    f"<!-- auto-updated {ref_ts}; window={days}d; refine_events={len(refine_events)} -->",
                    *[f"- {r}" for r in safe_rules],
                    "",
                ]
            )
            _atomic_write_text(prefs_path, content, mode=0o600)
            result["prefs_updated"] = True
            result["prefs_reason"] = "updated"
            result["rules_count"] = len(safe_rules)
            result["prefs_path"] = str(prefs_path)

    # --- B. Bounded source_engagement_weights.json ---
    weights_payload = compute_source_engagement_weights(events)
    if weights_payload["weights"]:
        weights_path = tenant.project_state_dir / "exports" / "source_engagement_weights.json"
        _atomic_write_text(
            weights_path,
            json.dumps(weights_payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o644,
        )
        result["weights_updated"] = True
        result["weights_path"] = str(weights_path)
    return result


def _load_posts_for_report(tenant: TenantConfig) -> list[dict[str, Any]]:
    kb_summary = tenant.kb_dir / "07_posts_published_summary.json"
    if kb_summary.is_file():
        try:
            data = json.loads(kb_summary.read_text(encoding="utf-8"))
            posts = data.get("posts") if isinstance(data, dict) else []
            if isinstance(posts, list):
                return posts
        except Exception:
            pass
    return []


def generate_monthly_report(
    tenant: TenantConfig,
    *,
    telemetry_store: TelemetryStore | None = None,
    state_dir: Path | None = None,
    days: int = 30,
    now: datetime | None = None,
) -> str:
    """Generate a crisp 1-page Day-30 curation & tuning report (Markdown)."""
    ref_now = now or datetime.now(_CST)
    store = telemetry_store or TelemetryStore()
    events = store.read_recent_events(days=days, tenant_id=tenant.tenant_id, now=ref_now)
    posts = _load_posts_for_report(tenant)

    organic = [
        p
        for p in posts
        if p.get("traffic_signal") == "organic_high_save"
        or (not p.get("traffic_signal") and int(p.get("likes") or 0) >= 30 and (int(p.get("collects") or 0) / max(int(p.get("likes") or 0), 1)) >= 0.40)
    ]
    organic.sort(
        key=lambda p: (
            float(p.get("collect_like_ratio") if p.get("collect_like_ratio") is not None else int(p.get("collects") or 0) / max(int(p.get("likes") or 0), 1)),
            int(p.get("collects") or 0),
        ),
        reverse=True,
    )
    top3 = organic[:3]

    boosted = [
        p
        for p in posts
        if p.get("traffic_signal") == "suspected_boost"
        or (not p.get("traffic_signal") and int(p.get("likes") or 0) >= 500 and (int(p.get("collects") or 0) / max(int(p.get("likes") or 0), 1)) < 0.08)
    ]
    boosted.sort(
        key=lambda p: (
            float(p.get("collect_like_ratio") if p.get("collect_like_ratio") is not None else int(p.get("collects") or 0) / max(int(p.get("likes") or 0), 1)),
            -int(p.get("likes") or 0),
        )
    )
    bottom2 = boosted[:2]

    refine_counter: Counter[str] = Counter()
    rule_counter: Counter[str] = Counter()
    for ev in events:
        if ev.get("event") == "draft_refined":
            instr = str(ev.get("instruction") or "").strip()
            if instr and not instr.startswith("请仅修正以下合规表达"):
                refine_counter[instr] += 1
        elif ev.get("event") in {"seatbelt_triggered", "seatbelt_fixed"}:
            for rid in ev.get("rule_ids") or []:
                rule_counter[str(rid)] += 1

    weights_payload = compute_source_engagement_weights(events)
    lines = [
        f"# {tenant.display_name} · 月度精选与调优建议（近 {days} 天）",
        "",
        f"> 生成时间：{ref_now.strftime('%Y-%m-%d %H:%M')}｜扫描工作台无感事件：{len(events)} 条｜实发帖样本：{len(posts)} 篇",
        "",
        "## 一、标杆候选 Top 3（自然流高藏赞比，人工点头后可收录）",
        "",
    ]
    if top3:
        for i, p in enumerate(top3, start=1):
            lk = int(p.get("likes") or 0)
            cl = int(p.get("collects") or 0)
            ratio = float(p.get("collect_like_ratio") if p.get("collect_like_ratio") is not None else cl / max(lk, 1))
            lines.append(f"{i}. **{p.get('title') or ''}**（藏赞比 `{ratio:.2f}`｜收藏 {cl} · 点赞 {lk} · 发布 {p.get('date') or ''}）")
        lines.extend(
            [
                "",
                "可直接复制进 `golden_posts_2027.yaml` 的候选片段（请补齐 `post_id` 与 1 句 `why_golden`）：",
                "```yaml",
                "posts:",
            ]
        )
        for p in top3:
            lines.extend(
                [
                    f'  - post_id: "{p.get("id") or "<从 posts.json 填入>"}"',
                    '    column: "<家业有明方|保障有明解|思考有明见|时间有明迹|新事有明讯>"',
                    f'    why_golden: "高藏赞比参考：{p.get("title") or ""}"',
                    '    approved_by: "Mika"',
                    f'    approved_date: "{ref_now.date().isoformat()}"',
                ]
            )
        lines.append("```")
    else:
        lines.append("- 暂无达到阈值的高留存标杆候选。")

    lines.extend(["", "## 二、反面复盘 Bottom 2（疑似投流 / 高赞低藏公告感）", ""])
    if bottom2:
        for i, p in enumerate(bottom2, start=1):
            lk = int(p.get("likes") or 0)
            cl = int(p.get("collects") or 0)
            ratio = float(p.get("collect_like_ratio") if p.get("collect_like_ratio") is not None else cl / max(lk, 1))
            lines.append(f"{i}. **{p.get('title') or ''}**（点赞 {lk} · 收藏 {cl} · 藏赞比 `{ratio:.2f}`）")
    else:
        lines.append("- 暂无疑似投流或高赞低藏样本。")

    lines.extend(["", "## 三、团队高频微调指令 Top 5", ""])
    if refine_counter:
        for instr, cnt in refine_counter.most_common(5):
            lines.append(f"- `{cnt} 次`：{instr}")
    else:
        lines.append("- 暂无足够微调记录（积累 ≥5 条后每周日自动提炼偏好）。")

    lines.extend(["", "## 四、隐形安全带高频触发规则 Top 5", ""])
    if rule_counter:
        for rid, cnt in rule_counter.most_common(5):
            lines.append(f"- `{rid}`：{cnt} 次")
    else:
        lines.append("- 本周期暂无硬红线触发记录。")

    lines.extend(["", "## 五、上游播客 / 书单 / 选题信源冷热榜", ""])
    if weights_payload["sources"]:
        for row in weights_payload["sources"][:10]:
            lines.append(
                f"- **{row['source_name']}**（权重 `{row['weight']:.2f}`｜点开 {row['picks']} · 深挖 {row['mines']} · 复制采纳 {row['adopts']}）"
            )
    else:
        lines.append("- 暂无足够采纳行为数据（当前所有信源均维持默认权重 `1.00`）。")

    prefs_path = resolve_studio_state_dir(tenant, state_dir) / "learned_editorial_prefs.md"
    if prefs_path.is_file() and prefs_path.read_text(encoding="utf-8", errors="replace").strip():
        lines.extend(["", "## 附：当前已自动生效的团队偏好", "", prefs_path.read_text(encoding="utf-8", errors="replace").strip()])

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Content Studio silent feedback aggregator & monthly report.")
    parser.add_argument("--tenant", required=True, help="Tenant ID (e.g. sunlife)")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--run-weekly", action="store_true")
    parser.add_argument("--monthly-report", action="store_true")
    args = parser.parse_args(argv)

    reg = TenantRegistry()
    tenant = reg.get(args.tenant)
    if tenant is None:
        print(f"ERROR: Unknown tenant: {args.tenant}", file=sys.stderr)
        return 1

    if args.run_weekly:
        res = run_weekly_aggregation(tenant, days=args.days)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.monthly_report or not args.run_weekly:
        print(generate_monthly_report(tenant, days=args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
