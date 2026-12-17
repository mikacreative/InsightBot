"""Synthesis brain: turns Profile + Episodic Delta Slices + Unified Facts into visual, scannable Findings."""

from __future__ import annotations

from copy import deepcopy
import json
import re
import sys
from pathlib import Path
from typing import Any

from .models import (
    BriefPackage,
    ConnectorStatus,
    ContentSeed,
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
                    "section": {
                        "type": "string",
                        "description": "归属编辑分栏名称（若项目配置了 sections，必须严格填其中一个分栏名；未配置时可为空字符串）。",
                    },
                    "source_subject": {
                        "type": "string",
                        "description": "洞察的真实起点主体或趋势主题（如『友邦 AIA 内地策略』、『不太保险播客』），不要写成『永明 vs 某品牌』。",
                    },
                    "headline": {
                        "type": "string",
                        "description": "鲜明、克制的一句话标题（不超过26字，完整表达不截断）。",
                    },
                    "claim_type": {
                        "type": "string",
                        "enum": ["trend", "case", "audience", "opportunity", "signal", "insight"],
                    },
                    "what_happened": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "1-2条极精炼的短句要点（每条不超过44字），客观交代事实或播客核心观点，绝不写密集长段落。",
                    },
                    "highlight_mechanism": {
                        "type": "string",
                        "description": "1句点出核心机制或反常识亮点（不超过55字）。",
                    },
                    "brand_relevance": {
                        "type": "string",
                        "description": "单列的『对目标品牌的启示』，1句话落到具体项目/选题/动作（不超过68字）。",
                    },
                    "boundary": {
                        "type": "string",
                        "description": "一句话样本/时效/适用边界（不超过40字）。",
                    },
                    "discussion_question": {
                        "type": "string",
                        "description": "1个可直接带入内部策略会的具体问题（不超过38字）。",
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
                        "description": "仅对本期最值得视觉化的1-2条重点洞察配图（bar_chart/comparison_matrix/timeline_steps），其余条填 kind='none' 以保持邮件轻量；严禁编造未经事实池证实的数字！",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["none", "bar_chart", "comparison_matrix", "timeline_steps"],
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
                    "section",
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


COMPETITOR_BRAND_RE = re.compile(
    r"(?:友邦|(?<![A-Za-z])AIA(?![A-Za-z])|保诚|Prudential|富卫|(?<![A-Za-z])FWD(?![A-Za-z])|"
    r"宏利|Manulife|安盛|(?<![A-Za-z])AXA(?![A-Za-z])|万通|周大福)",
    re.I,
)
AGENCY_META_RE = re.compile(
    r"(?:笔记日均|内容为什么好做|投流|起号|小红书运营|内容运营方法)",
    re.I,
)
TAX_RUMOR_RE = re.compile(r"(?:征税传闻|查税传闻)", re.I)


def classify_seed_eligibility(finding_or_dict: Any, *, declared: str = "") -> str:
    """Deterministically route findings into ``publishable_seed`` vs ``strategy_only``.

    Any competitor brand news, agency/ops meta discussion, unverified tax/regulatory rumor,
    ``竞品与监管`` pillar item, or explicitly declared ``strategy_only`` item is forced to
    ``strategy_only`` so it stays in the strategy brief without leaking into XHS content seeds.
    """
    if isinstance(finding_or_dict, dict):
        get_val = finding_or_dict.get
    else:
        get_val = lambda k, default="": getattr(finding_or_dict, k, default)

    declared_val = str(declared or get_val("seed_eligibility") or "").strip().lower()
    if declared_val == "strategy_only":
        return "strategy_only"

    pillar = str(get_val("pillar") or "").strip()
    if pillar == "竞品与监管":
        return "strategy_only"

    headline = str(get_val("headline") or "").strip()
    source_subject = str(get_val("source_subject") or "").strip()
    raw_seed = get_val("content_seed")
    if isinstance(raw_seed, ContentSeed):
        xhs_angle_title = raw_seed.xhs_angle_title
    elif isinstance(raw_seed, dict):
        xhs_angle_title = str(raw_seed.get("xhs_angle_title") or "").strip()
    else:
        xhs_angle_title = ""

    for text in (headline, source_subject, xhs_angle_title):
        if not text:
            continue
        if COMPETITOR_BRAND_RE.search(text) or AGENCY_META_RE.search(text) or TAX_RUMOR_RE.search(text):
            return "strategy_only"

    return "publishable_seed"


def _extract_taxonomy_config(profile: dict[str, Any]) -> dict[str, Any]:
    """Extract opt-in structured taxonomy & content_seed config from ``profile.procedural.taxonomy``."""
    procedural = profile.get("procedural") if isinstance(profile.get("procedural"), dict) else {}
    raw = procedural.get("taxonomy") if isinstance(procedural.get("taxonomy"), dict) else {}
    pillars = [str(p).strip() for p in (raw.get("pillars") or []) if str(p).strip()]
    xhs_columns = [str(c).strip() for c in (raw.get("xhs_columns") or []) if str(c).strip()]
    return {
        "pillars": list(dict.fromkeys(pillars)),
        "xhs_columns": list(dict.fromkeys(xhs_columns)),
        "enable_content_seed": bool(raw.get("enable_content_seed", False)),
        "enable_horizon": bool(raw.get("enable_horizon", False)),
    }


def _build_synthesis_schema(profile: dict[str, Any]) -> dict[str, Any]:
    """Clone ``SYNTHESIS_SCHEMA`` and conditionally inject opt-in taxonomy / horizon / content_seed fields."""
    schema = deepcopy(SYNTHESIS_SCHEMA)
    tax = _extract_taxonomy_config(profile)
    item_schema = schema["properties"]["findings"]["items"]
    props = item_schema["properties"]
    req = list(item_schema["required"])

    if tax["pillars"]:
        props["pillar"] = {
            "type": "string",
            "enum": tax["pillars"],
            "description": f"内容归属支柱（必须严格从以下枚举中单选）：{' / '.join(tax['pillars'])}。",
        }
        req.append("pillar")

    if tax["xhs_columns"]:
        props["xhs_column"] = {
            "type": "string",
            "enum": tax["xhs_columns"],
            "description": f"小红书归属栏目（必须严格从以下枚举中单选）：{' / '.join(tax['xhs_columns'])}。",
        }
        req.append("xhs_column")

    if tax["enable_horizon"]:
        props["horizon"] = {
            "type": "string",
            "description": "1句中长期趋势/影响周期判断（如『1–3 年长线影响：...』，严格不超过36字）。",
        }
        req.append("horizon")

    if tax["enable_content_seed"]:
        props["seed_eligibility"] = {
            "type": "string",
            "enum": ["publishable_seed", "strategy_only"],
            "description": (
                "选题可发属性：仅当该条面向35-55岁高净值家庭4大支柱（财富/传承/下一代/健康）且零同业竞品名、"
                "非运营/投流元讨论、非未核实征税/查税传闻时填 publishable_seed；"
                "凡涉及竞品（友邦/AIA/保诚/Prudential/富卫/FWD/宏利/Manulife/安盛/AXA/万通/周大福）、"
                "竞品与监管支柱、笔记日均/起号/投流/小红书运营方法、或征税/查税传闻，一律填 strategy_only。"
            ),
        }
        req.append("seed_eligibility")
        props["content_seed"] = {
            "type": "object",
            "description": (
                "面向社媒内容团队的可落地选题种子（极致精炼，严格控字数）。"
                "当 seed_eligibility 为 strategy_only 时必须留空（xhs_angle_title=''，expansion_lines=[]，compliance_pitfall=''）。"
            ),
            "properties": {
                "xhs_angle_title": {
                    "type": "string",
                    "description": "可直接用作小红书切口的标题方向（严禁出现任何同业竞品名；strategy_only 时填空字符串；否则严格不超过24字）。",
                },
                "expansion_lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "2条核心展开抓手（strategy_only 时填空数组；否则每条严格不超过45字）。",
                },
                "compliance_pitfall": {
                    "type": "string",
                    "description": "1句具体合规/口径避坑提醒（strategy_only 时填空字符串；否则严格不超过48字）。",
                },
            },
            "required": ["xhs_angle_title", "expansion_lines", "compliance_pitfall"],
            "additionalProperties": False,
        }
        req.append("content_seed")

    item_schema["required"] = req
    return schema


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
        char_cap = 1600 if f.content_level in ("podcast_transcript_digest", "book_card") else 900
        lines = [
            f"[{f.fact_id}] {f.title} ({' | '.join(meta_parts)})",
            f"URL: {f.url}",
            f"正文/摘要: {f.content[:char_cap]}",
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
    raw_sections = procedural.get("sections") if isinstance(procedural.get("sections"), list) else []
    sections_cfg: list[dict[str, Any]] = [
        {
            "name": str(s.get("name") or "").strip(),
            "max_items": max(1, min(4, int(s.get("max_items", 2)))),
            "focus": str(s.get("focus") or "").strip(),
        }
        for s in raw_sections
        if isinstance(s, dict) and str(s.get("name") or "").strip()
    ]
    default_max = sum(s["max_items"] for s in sections_cfg) if sections_cfg else 3
    max_findings = int(procedural.get("max_findings", default_max))
    guidelines = list(procedural.get("guidelines") or [])
    tax = _extract_taxonomy_config(profile)
    active_schema = _build_synthesis_schema(profile)

    section_rule = ""
    if sections_cfg:
        sec_desc = "；".join(f"『{s['name']}』(上限{s['max_items']}条：{s['focus']})" for s in sections_cfg)
        section_rule = (
            f"8. **严格分栏与单栏上限**：每条洞察的 `section` 必须严格填写以下分栏名之一，且每栏不超过上限（无优质新素材时宁缺毋滥，不要凑数）：{sec_desc}。\n"
        )

    taxonomy_rule = ""
    tax_parts: list[str] = []
    if tax["pillars"]:
        tax_parts.append(f"`pillar` 严格单选：{' / '.join(tax['pillars'])}")
    if tax["xhs_columns"]:
        tax_parts.append(f"`xhs_column` 严格单选：{' / '.join(tax['xhs_columns'])}")
    if tax["enable_horizon"]:
        tax_parts.append("`horizon` 写清时间周期影响（≤36字）")
    if tax["enable_content_seed"]:
        tax_parts.append(
            "`seed_eligibility` 严格区分 `publishable_seed` 与 `strategy_only`："
            "凡竞品动向（友邦/AIA/保诚/Prudential/富卫/FWD/宏利/Manulife/安盛/AXA/万通/周大福）、"
            "运营/投流/起号元讨论或未核实征税/查税传闻必须标 `strategy_only` 且 `content_seed` 留空；"
            "仅面向35-55岁高净值家庭4大支柱真问题且零竞品名的条目标 `publishable_seed` 并生成 `content_seed`"
            "（1句小红书切口标题 ≤24字、2条展开抓手每条 ≤45字、1句合规避坑提醒 ≤48字）"
        )
    if tax_parts:
        taxonomy_rule = f"9. **结构化归类与选题种子**：{'；'.join(tax_parts)}。\n"

    instructions = (
        "你是顶级营销传播公司的策略情报主编。你的读者是公司 GM、策略总监及客户高层，他们每天只有 60 秒扫读邮件，极度反感冗长段落和空洞套话。\n"
        "请严格依据【项目上下文】、【当前生效指导准则】、【历史去重切片】与【事实池】，交付高信息密度、极易扫读的分栏情报简报。\n"
        "硬性铁律：\n"
        "1. **从洞察来源本身出发叙事**：先交代来源品牌/播客/人群发生了什么，再单列『对目标品牌的启示』——不要把整条写成『我方 vs 竞品』对比。\n"
        "2. **单条极致压缩**：`what_happened` 只给 1-2 条极简短句（每条 ≤44 字），`highlight_mechanism` ≤55 字，`brand_relevance` ≤68 字，让每条在邮件里 15 秒可读完。\n"
        "3. **克制配图**：仅对本期最有真实数字对比或强结构价值的 **1-2 条头条**配 `bar_chart` / `comparison_matrix` / `timeline_steps`，其余条将 `visual.kind` 设为 `none`；**绝不编造任何不存在于事实池的数字**！\n"
        "4. **严格引用 fact_id**：每条判断必须绑定真实存在的 fact_id，并为每个引用来源写 1 句核心摘录（`source_takeaways`）。来自播客 Shownotes、播客全文精炼或书单的洞察须写清节目/书名与核心观点。\n"
        "5. **严格避开历史已报旧话题**，除非有实质新增维度或数据。\n"
        f"6. 产出总数严格不超过 {max_findings} 条。\n"
        "7. 不泄露未公开内部报价、预算或未确认内部名单；前台字段不出现 API、token、爬虫、连接器等技术词汇。\n"
        + section_rule
        + taxonomy_rule
    )

    prompt_sections = [
        "## 项目上下文（Semantic）",
        json.dumps(semantic, ensure_ascii=False, indent=2),
        "## 当前生效指导准则（必须严格遵守）",
        json.dumps(
            {
                "max_findings": max_findings,
                "tone": procedural.get("tone"),
                "sections": sections_cfg,
                "guidelines": guidelines,
            },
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

    if tax["enable_content_seed"] and max_findings >= 4:
        max_out_tokens = 12288
    elif max_findings >= 4:
        max_out_tokens = 6144
    else:
        max_out_tokens = 5120

    raw_obj, llm_meta = dmx_llm.call_json(
        prompt,
        active_schema,
        schema_name="adaptive_brief_synthesis_v3",
        instructions=instructions,
        web_search=False,
        reasoning_effort="low",
        max_output_tokens=max_out_tokens,
        timeout=180,
    )

    valid_ids = {f.fact_id for f in text_facts}
    valid_pillars = set(tax["pillars"])
    valid_columns = set(tax["xhs_columns"])
    section_caps = {s["name"]: s["max_items"] for s in sections_cfg}
    section_order = [s["name"] for s in sections_cfg]
    section_counts: dict[str, int] = {}

    grounded_findings: list[Finding] = []
    for item in raw_obj.get("findings") or []:
        if len(grounded_findings) >= max_findings:
            break
        cited = [fid for fid in (item.get("fact_ids") or []) if fid in valid_ids]
        if not cited:
            continue
        sec_name = str(item.get("section") or "").strip()
        if section_caps:
            if sec_name not in section_caps:
                sec_name = section_order[0]
            if section_counts.get(sec_name, 0) >= section_caps[sec_name]:
                continue
            section_counts[sec_name] = section_counts.get(sec_name, 0) + 1
        takeaways = {
            str(t.get("fact_id")): str(t.get("one_liner") or "").strip()
            for t in (item.get("source_takeaways") or [])
            if isinstance(t, dict) and str(t.get("fact_id")) in valid_ids
        }
        bullets = [str(b).strip() for b in (item.get("what_happened") or []) if str(b).strip()][:3]
        mechanism = str(item.get("highlight_mechanism") or "").strip()
        summary_line = "；".join(bullets[:2]) + (f"（机制：{mechanism}）" if mechanism else "")

        raw_pillar = str(item.get("pillar") or "").strip()
        pillar = raw_pillar if (not valid_pillars or raw_pillar in valid_pillars) else ""
        if not valid_pillars:
            pillar = ""

        raw_col = str(item.get("xhs_column") or "").strip()
        xhs_column = raw_col if (not valid_columns or raw_col in valid_columns) else ""
        if not valid_columns:
            xhs_column = ""

        horizon = str(item.get("horizon") or "").strip() if tax["enable_horizon"] else ""
        seed = ContentSeed.from_dict(item.get("content_seed")) if tax["enable_content_seed"] else None
        if seed is not None:
            seed.expansion_lines = seed.expansion_lines[:3]

        finding_obj = Finding(
            finding_id=f"finding-{len(grounded_findings) + 1}",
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
            section=sec_name,
            pillar=pillar,
            xhs_column=xhs_column,
            horizon=horizon,
            content_seed=seed,
            seed_eligibility=str(item.get("seed_eligibility") or "").strip(),
        )
        eligibility = classify_seed_eligibility(
            finding_obj,
            declared=str(item.get("seed_eligibility") or "").strip(),
        )
        finding_obj.seed_eligibility = eligibility
        if eligibility == "strategy_only":
            finding_obj.content_seed = None
        grounded_findings.append(finding_obj)

    if section_order:
        order_idx = {name: i for i, name in enumerate(section_order)}
        grounded_findings.sort(key=lambda f: order_idx.get(f.section, 999))
        for i, f in enumerate(grounded_findings, start=1):
            f.finding_id = f"finding-{i}"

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
