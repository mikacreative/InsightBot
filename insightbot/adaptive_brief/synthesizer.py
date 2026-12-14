"""Synthesis brain: turns Profile + Episodic Delta Slices + Unified Facts into visual, scannable Findings."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .models import (
    BriefPackage,
    ConnectorStatus,
    Finding,
    MetricFact,
    TextFact,
    VisualSpec,
    current_profile_rev,
    now_cst_iso,
)

from . import _llm as dmx_llm


SYNTHESIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "scope_line": {
            "type": "string",
            "description": "1句面向业务读者的观察范围说明（不含任何API/成本/技术术语），不超过60字。",
        },
        "executive_summary": {
            "type": "string",
            "description": "1-2句开门见山的本期总判断，不超过95字。",
        },
        "delta_vs_previous": {
            "type": "string",
            "description": "1句话交代与上期关注点的衔接或新增视角，不超过80字。",
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source_subject": {
                        "type": "string",
                        "description": "洞察的真实起点主体或趋势主题（如『友邦 AIA 内地策略』、『高净值家庭传承需求』），不要写成『永明 vs 某品牌』。",
                    },
                    "headline": {
                        "type": "string",
                        "description": "鲜明、克制的一句话标题（不超过28字，完整表达不截断）。",
                    },
                    "claim_type": {
                        "type": "string",
                        "enum": ["trend", "case", "audience", "opportunity", "signal", "insight"],
                    },
                    "what_happened": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2-3条极精炼的短句要点（每条不超过48字），客观交代来源品牌做法或趋势/人群事实，禁止大段文字。",
                    },
                    "highlight_mechanism": {
                        "type": "string",
                        "description": "1-2句拆解其真正亮点或底层机制（不超过85字）。",
                    },
                    "brand_relevance": {
                        "type": "string",
                        "description": "单列的『对目标品牌的启示』，结合其内地营销/人群/项目机会给具体启发（不超过95字）。",
                    },
                    "boundary": {
                        "type": "string",
                        "description": "一句话样本/时效/适用边界（不超过45字）。",
                    },
                    "discussion_question": {
                        "type": "string",
                        "description": "1个可直接带入内部策略会的具体问题（不超过42字）。",
                    },
                    "fact_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "仅填事实池中实际存在的 fact_id（如 F001），1-5个。",
                    },
                    "source_takeaways": {
                        "type": "array",
                        "description": "为每个引用的 fact_id 提供1句核心摘录（不超过70字），用于信息源清单展示。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "fact_id": {"type": "string"},
                                "one_liner": {"type": "string"},
                            },
                            "required": ["fact_id", "one_liner"],
                            "additionalProperties": False,
                        },
                    },
                    "visual": {
                        "type": "object",
                        "description": "为本条洞察配1张结构化图表或矩阵以显著降低文字密度；严禁编造未经事实池证实的数字！无真实可比数字时请用 comparison_matrix 或 timeline_steps。",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["bar_chart", "comparison_matrix", "timeline_steps"],
                            },
                            "title": {"type": "string"},
                            "subtitle": {"type": "string"},
                            "unit": {"type": "string"},
                            "bars": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "label": {"type": "string"},
                                        "value": {"type": "number"},
                                        "display": {"type": "string"},
                                        "note": {"type": "string"},
                                    },
                                    "required": ["label", "value", "display", "note"],
                                    "additionalProperties": False,
                                },
                            },
                            "columns": {"type": "array", "items": {"type": "string"}},
                            "rows": {
                                "type": "array",
                                "items": {"type": "array", "items": {"type": "string"}},
                            },
                            "steps": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "stage": {"type": "string"},
                                        "label": {"type": "string"},
                                        "detail": {"type": "string"},
                                    },
                                    "required": ["stage", "label", "detail"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["kind", "title", "subtitle", "unit", "bars", "columns", "rows", "steps"],
                        "additionalProperties": False,
                    },
                    "delta_note": {
                        "type": "string",
                        "description": "相对上期的新视角说明（可为空）。",
                    },
                },
                "required": [
                    "source_subject",
                    "headline",
                    "claim_type",
                    "what_happened",
                    "highlight_mechanism",
                    "brand_relevance",
                    "boundary",
                    "discussion_question",
                    "fact_ids",
                    "source_takeaways",
                    "visual",
                    "delta_note",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["scope_line", "executive_summary", "delta_vs_previous", "findings"],
    "additionalProperties": False,
}


def _format_facts_for_prompt(facts: list[TextFact], metrics: list[MetricFact]) -> str:
    blocks: list[str] = []
    if metrics:
        blocks.append("## 确定性统计底表（图表数字优先引用此处）")
        for m in metrics:
            blocks.append(f"### [{m.metric_id}] {m.title}（{m.window}）\n口径：{m.methodology}")
            blocks.append(json.dumps(m.rows, ensure_ascii=False))

    blocks.append("## 采集到的事实池（必须严格引用 fact_id，严禁编造链接、日期或数字）")
    for f in facts:
        meta_parts = [
            f"source={f.source_name}",
            f"connector={f.connector}",
            f"level={f.content_level}",
            f"date={f.published_at or '未标日期'}",
            f"query={f.query}",
        ]
        if f.metrics:
            meta_parts.append(f"metrics={json.dumps(f.metrics, ensure_ascii=False)}")
        lines = [
            f"[{f.fact_id}] {f.title} ({' | '.join(meta_parts)})",
            f"URL: {f.url}",
            f"正文/摘要: {f.content[:900]}",
        ]
        if f.comments:
            cmt_lines = []
            for c in f.comments[:5]:
                sub = f" [回复: {' / '.join(c['sub_replies'])}]" if c.get("sub_replies") else ""
                cmt_lines.append(f"  - {c['author']}(赞{c['likes']}): {c['content']}{sub}")
            lines.append("热门评论原文:\n" + "\n".join(cmt_lines))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _format_episodes_compact(episodes: list[dict[str, Any]]) -> str:
    if not episodes:
        return "（本轮为第 1 期基线建立，无历史期次。）"
    lines: list[str] = []
    for ep in episodes[-5:]:
        lines.append(
            f"- {ep.get('round_label')} ({ep.get('date')}): "
            f"已报主题={'; '.join(ep.get('covered_topics') or [])}"
        )
    return "\n".join(lines)


def _parse_visual(raw: dict[str, Any] | None) -> VisualSpec | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip()
    title = str(raw.get("title") or "").strip()
    if kind not in ("bar_chart", "comparison_matrix", "timeline_steps") or not title:
        return None
    bars = [b for b in (raw.get("bars") or []) if isinstance(b, dict) and b.get("label")]
    cols = [str(c) for c in (raw.get("columns") or []) if str(c).strip()]
    rows = [
        [str(cell) for cell in r]
        for r in (raw.get("rows") or [])
        if isinstance(r, list) and any(str(x).strip() for x in r)
    ]
    steps = [s for s in (raw.get("steps") or []) if isinstance(s, dict) and s.get("label")]
    if kind == "bar_chart" and not bars:
        return None
    if kind == "comparison_matrix" and (not cols or not rows):
        return None
    if kind == "timeline_steps" and not steps:
        return None
    return VisualSpec(
        kind=kind,
        title=title,
        subtitle=str(raw.get("subtitle") or "").strip(),
        unit=str(raw.get("unit") or "").strip(),
        bars=bars[:6],
        columns=cols[:5],
        rows=rows[:6],
        steps=steps[:5],
    )


def synthesize_brief(
    profile: dict[str, Any],
    episodes: list[dict[str, Any]],
    text_facts: list[TextFact],
    metric_facts: list[MetricFact],
    connector_statuses: list[ConnectorStatus],
    *,
    issue_id: str,
    round_label: str,
    window_label: str,
    adjustment_banner: str = "",
    edition: str = "",
    edition_title: str = "",
    edition_focus: str = "",
) -> BriefPackage:
    """Synthesize grounded, visually structured findings and enforce fact_id verification in code."""
    semantic = profile.get("semantic") or {}
    procedural = profile.get("procedural") or {}
    max_findings = int(procedural.get("max_findings", 3))
    guidelines = list(procedural.get("guidelines") or [])

    instructions = (
        "你是顶级营销传播公司的策略情报主编。你的读者是公司 GM、策略总监及客户高层，他们极度反感大段密集文字和空洞套话。\n"
        "请严格依据【项目上下文】、【当前生效指导准则】、【历史去重切片】与【事实池】，交付高扫读性、有清晰视觉结构的情报简报。\n"
        "硬性铁律：\n"
        "1. **从洞察来源本身出发叙事**：先讲清楚来源品牌做了什么、或市场/人群趋势发生了什么，再提炼『亮点机制』，最后单列『对目标品牌的启示』——不要把整条写成『我方 vs 竞品』对比。\n"
        "2. **文字极致降密**：`what_happened` 只给 2-3 条短句要点（每条 ≤48 字），绝不写密集长段落。\n"
        "3. **强制视觉化**：每条洞察必须配 1 个结构化 `visual`：\n"
        "   - 若事实池/统计底表有真实可比数字（如保费增速、占比、互动中位数、规模数据），用 `bar_chart`；\n"
        "   - 若是案例机制/策略拆解/人群分化，用 `comparison_matrix`（2-4行×3-4列，单元格精简）或 `timeline_steps`（3-4步演化/路径）。\n"
        "   - **绝不编造任何不存在于事实池的数字**！\n"
        "4. **严格引用 fact_id**：每条判断必须绑定真实存在的 fact_id，并为每个引用来源写 1 句核心摘录（`source_takeaways`）。\n"
        "5. **严格避开历史已报旧话题**，除非有实质新增维度或数据。\n"
        f"6. 产出数量严格不超过 {max_findings} 条。\n"
        "7. 不泄露未公开内部报价、预算或未确认内部名单；前台字段不出现 API、token、爬虫、连接器等技术词汇。"
    )

    prompt_sections = [
        "## 项目上下文（Semantic）",
        json.dumps(semantic, ensure_ascii=False, indent=2),
        "## 当前生效指导准则（必须严格遵守）",
        json.dumps(
            {"max_findings": max_findings, "tone": procedural.get("tone"), "guidelines": guidelines},
            ensure_ascii=False,
            indent=2,
        ),
    ]
    if edition_focus:
        prompt_sections.extend(["## 本期专题编辑重心", edition_focus])
    prompt_sections.extend(
        [
            "## 本轮刚刚应用的反馈调整",
            adjustment_banner or "（无新反馈调整，按当前 Profile 基线运行）",
            "## 历史期次去重切片（避免重复旧话题）",
            _format_episodes_compact(episodes),
            _format_facts_for_prompt(text_facts, metric_facts),
        ]
    )
    prompt = "\n\n".join(prompt_sections)

    raw_obj, llm_meta = dmx_llm.call_json(
        prompt,
        SYNTHESIS_SCHEMA,
        schema_name="adaptive_brief_synthesis_v2",
        instructions=instructions,
        web_search=False,
        reasoning_effort="low",
        max_output_tokens=5120,
        timeout=180,
    )

    valid_ids = {f.fact_id for f in text_facts}
    grounded_findings: list[Finding] = []
    for i, item in enumerate((raw_obj.get("findings") or [])[:max_findings], start=1):
        cited = [fid for fid in (item.get("fact_ids") or []) if fid in valid_ids]
        if not cited:
            continue
        takeaways = {
            str(t.get("fact_id")): str(t.get("one_liner") or "").strip()
            for t in (item.get("source_takeaways") or [])
            if isinstance(t, dict) and str(t.get("fact_id")) in valid_ids
        }
        bullets = [str(b).strip() for b in (item.get("what_happened") or []) if str(b).strip()][:4]
        mechanism = str(item.get("highlight_mechanism") or "").strip()
        summary_line = "；".join(bullets[:2]) + (f"（机制：{mechanism}）" if mechanism else "")
        grounded_findings.append(
            Finding(
                finding_id=f"finding-{i}",
                source_subject=str(item.get("source_subject") or "").strip(),
                headline=str(item.get("headline") or "").strip(),
                claim_type=str(item.get("claim_type") or "trend"),
                what_happened=bullets,
                highlight_mechanism=mechanism,
                brand_relevance=str(item.get("brand_relevance") or "").strip(),
                boundary=str(item.get("boundary") or "").strip(),
                discussion_question=str(item.get("discussion_question") or "").strip(),
                fact_ids=cited,
                source_takeaways=takeaways,
                visual=_parse_visual(item.get("visual")),
                delta_note=str(item.get("delta_note") or "").strip(),
                judgment=summary_line,
            )
        )

    return BriefPackage(
        project_id=str(profile.get("project_id") or "unknown"),
        display_name=str(profile.get("display_name") or semantic.get("brand") or "Project"),
        issue_id=issue_id,
        round_label=round_label,
        generated_at=now_cst_iso(),
        window_label=window_label,
        scope_line=str(raw_obj.get("scope_line") or window_label).strip(),
        profile_rev=current_profile_rev(profile),
        adjustment_banner=adjustment_banner,
        executive_summary=str(raw_obj.get("executive_summary") or "").strip(),
        delta_vs_previous=str(raw_obj.get("delta_vs_previous") or "").strip(),
        findings=grounded_findings,
        text_facts=text_facts,
        metric_facts=metric_facts,
        connector_statuses=connector_statuses,
        active_guidelines=guidelines,
        llm_meta=llm_meta,
        edition=edition,
        edition_title=edition_title,
    )
