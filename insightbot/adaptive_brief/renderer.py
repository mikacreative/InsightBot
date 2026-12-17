"""Dual-layer business presentation renderers (zero ops/cost/prompt noise on reader-facing views)."""

from __future__ import annotations

import html
import json
from typing import Any

from .models import BriefPackage, TextFact, VisualSpec

CLAIM_LABELS = {
    "trend": ("行业趋势", "#0f766e", "#ccfbf1"),
    "case": ("标杆拆解", "#1d4ed8", "#dbeafe"),
    "audience": ("人群洞察", "#7c2d12", "#ffedd5"),
    "opportunity": ("增长机会", "#6d28d9", "#ede9fe"),
    "signal": ("市场信号", "#0f766e", "#ccfbf1"),
    "insight": ("策略洞察", "#1d4ed8", "#dbeafe"),
}


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _is_http_url(url: Any) -> bool:
    return str(url or "").strip().startswith(("http://", "https://"))


def _brand_short(brief: BriefPackage) -> str:
    name = (brief.display_name or brief.project_id or "品牌").strip()
    if "Sun Life" in name:
        return "Sun Life"
    return name


def _edition_heading(brief: BriefPackage) -> str:
    return (brief.edition_title or "市场与策略简报").strip()


def _render_visual_email(v: VisualSpec | None) -> str:
    """Render 100% email-client-safe visual block (pure inline HTML/CSS tables & bars)."""
    if not v:
        return ""
    sub = f"<div style='font-size:11px;color:#64748b;margin-top:2px;'>{_esc(v.subtitle)}</div>" if v.subtitle else ""
    header = (
        f"<div style='margin-bottom:10px;'>"
        f"<div style='font-size:12px;font-weight:700;color:#0b3b3c;letter-spacing:0.02em;'>{_esc(v.title)}</div>"
        f"{sub}</div>"
    )

    if v.kind == "bar_chart" and v.bars:
        max_val = max((abs(float(b.get("value") or 0)) for b in v.bars), default=1.0) or 1.0
        rows_html = []
        for idx, b in enumerate(v.bars):
            val = float(b.get("value") or 0)
            pct = max(8, min(100, int(round(abs(val) / max_val * 100))))
            bar_color = "#0b3b3c" if idx == 0 else ("#d99b00" if idx == 1 else "#475569")
            note = f"<div style='font-size:11px;color:#64748b;margin-top:2px;'>{_esc(b.get('note'))}</div>" if b.get("note") else ""
            rows_html.append(
                "<tr>"
                f"<td style='padding:5px 8px 5px 0;width:32%;font-size:12px;font-weight:600;color:#1e293b;vertical-align:top;'>{_esc(b.get('label'))}</td>"
                "<td style='padding:5px 0;width:68%;vertical-align:top;'>"
                "<table role='presentation' width='100%' cellpadding='0' cellspacing='0'><tr>"
                f"<td style='width:{pct}%;background:{bar_color};height:10px;border-radius:5px;font-size:1px;line-height:1px;'>&nbsp;</td>"
                "<td style='background:#e2e8f0;height:10px;border-radius:0 5px 5px 0;font-size:1px;line-height:1px;'>&nbsp;</td>"
                "</tr></table>"
                f"<div style='font-size:12px;font-weight:700;color:#0f172a;margin-top:3px;'>{_esc(b.get('display'))}</div>"
                f"{note}</td></tr>"
            )
        body = f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0'>{''.join(rows_html)}</table>"
    elif v.kind == "comparison_matrix" and v.columns and v.rows:
        ths = "".join(
            f"<th style='text-align:left;padding:6px 8px;background:#eef6f6;color:#0b3b3c;font-size:11.5px;border-bottom:1px solid #cbd5e1;'>{_esc(c)}</th>"
            for c in v.columns
        )
        trs = []
        for r in v.rows:
            tds = "".join(
                f"<td style='padding:6px 8px;font-size:12px;line-height:1.5;color:#1e293b;border-bottom:1px solid #f1f5f9;vertical-align:top;'>{_esc(cell)}</td>"
                for cell in r[: len(v.columns)]
            )
            trs.append(f"<tr>{tds}</tr>")
        body = (
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            f"style='border-collapse:collapse;background:#ffffff;border:1px solid #e2e8f0;border-radius:6px;'>"
            f"<thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody></table>"
        )
    elif v.kind == "timeline_steps" and v.steps:
        step_cells = []
        for idx, st in enumerate(v.steps, start=1):
            step_cells.append(
                "<tr>"
                f"<td style='width:24px;vertical-align:top;padding:5px 8px 5px 0;'>"
                f"<div style='width:20px;height:20px;border-radius:999px;background:#0b3b3c;color:#ffffff;font-size:11px;font-weight:700;text-align:center;line-height:20px;'>{idx}</div></td>"
                "<td style='padding:4px 0 8px;border-bottom:1px dashed #e2e8f0;vertical-align:top;'>"
                f"<span style='font-size:11px;font-weight:700;color:#b45309;background:#fef3c7;padding:1px 6px;border-radius:4px;margin-right:6px;'>{_esc(st.get('stage'))}</span>"
                f"<strong style='font-size:12.5px;color:#0f172a;'>{_esc(st.get('label'))}</strong>"
                f"<div style='font-size:12px;color:#475569;margin-top:2px;line-height:1.5;'>{_esc(st.get('detail'))}</div>"
                "</td></tr>"
            )
        body = f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0'>{''.join(step_cells)}</table>"
    else:
        return ""

    return (
        "<div style='margin:12px 0;padding:12px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;'>"
        f"{header}{body}</div>"
    )


def _render_visual_web(v: VisualSpec | None) -> str:
    """Render crisp SVG / structured visual for the read-only evidence web page."""
    if not v:
        return ""
    sub = f"<div class='vis-sub'>{_esc(v.subtitle)}</div>" if v.subtitle else ""

    if v.kind == "bar_chart" and v.bars:
        max_val = max((abs(float(b.get("value") or 0)) for b in v.bars), default=1.0) or 1.0
        row_h = 46
        svg_h = len(v.bars) * row_h + 12
        bar_elems = []
        colors = ["#0b3b3c", "#d99b00", "#0f766e", "#475569", "#64748b", "#94a3b8"]
        for i, b in enumerate(v.bars):
            y = 10 + i * row_h
            val = float(b.get("value") or 0)
            w = max(14, int(round(abs(val) / max_val * 380)))
            col = colors[i % len(colors)]
            bar_elems.append(
                f"<text x='0' y='{y + 15}' font-size='13' font-weight='600' fill='#0f172a'>{_esc(str(b.get('label'))[:16])}</text>"
                f"<rect x='180' y='{y + 4}' width='380' height='14' rx='7' fill='#e2e8f0'/>"
                f"<rect x='180' y='{y + 4}' width='{w}' height='14' rx='7' fill='{col}'/>"
                f"<text x='{180 + w + 10}' y='{y + 15}' font-size='12.5' font-weight='700' fill='#0f172a'>{_esc(b.get('display'))}</text>"
                + (
                    f"<text x='180' y='{y + 33}' font-size='11.5' fill='#64748b'>{_esc(str(b.get('note'))[:48])}</text>"
                    if b.get("note")
                    else ""
                )
            )
        inner = (
            f"<div class='svg-wrap'><svg viewBox='0 0 680 {svg_h}' width='100%' role='img' aria-label='{_esc(v.title)}'>"
            f"{''.join(bar_elems)}</svg></div>"
        )
    elif v.kind == "comparison_matrix" and v.columns and v.rows:
        ths = "".join(f"<th>{_esc(c)}</th>" for c in v.columns)
        trs = "".join(
            "<tr>" + "".join(f"<td>{_esc(cell)}</td>" for cell in r[: len(v.columns)]) + "</tr>"
            for r in v.rows
        )
        inner = f"<div class='table-wrap'><table class='matrix-tbl'><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>"
    elif v.kind == "timeline_steps" and v.steps:
        cards = []
        for idx, st in enumerate(v.steps, start=1):
            cards.append(
                "<div class='step-card'>"
                f"<div class='step-top'><span class='step-num'>{idx}</span>"
                f"<span class='step-stage'>{_esc(st.get('stage'))}</span></div>"
                f"<div class='step-label'>{_esc(st.get('label'))}</div>"
                f"<div class='step-detail'>{_esc(st.get('detail'))}</div>"
                "</div>"
            )
        inner = f"<div class='steps-grid'>{''.join(cards)}</div>"
    else:
        return ""

    return f"<div class='vis-card'><div class='vis-title'>{_esc(v.title)}</div>{sub}{inner}</div>"


def render_email_html(brief: BriefPackage, *, internal_mode: bool = True) -> str:
    """Render clean, airy, executive-grade HTML email (ZERO cost/ops/debug metadata)."""
    fmap = brief.fact_map()
    base_url = brief.evidence_url.strip()

    banner_html = ""
    if False and internal_mode and brief.adjustment_banner:
        banner_html = ""

    has_sections = any(bool(f.section) for f in brief.findings)
    compact_mode = has_sections or len(brief.findings) >= 3
    visuals_rendered = 0
    current_section = None
    findings_blocks: list[str] = []

    for idx, f in enumerate(brief.findings, start=1):
        if has_sections and f.section and f.section != current_section:
            current_section = f.section
            findings_blocks.append(
                "<tr><td style='padding:10px 28px 8px;'>"
                "<div style='font-size:13px;font-weight:800;color:#0b3b3c;letter-spacing:0.03em;"
                "padding-bottom:5px;border-bottom:2px solid #0b3b3c;'>"
                f"{_esc(current_section)}</div></td></tr>"
            )

        label, fg, bg = CLAIM_LABELS.get(f.claim_type, ("观察", "#334155", "#f1f5f9"))
        anchor_url = f"{base_url}#{f.finding_id}" if base_url else ""

        src_links = []
        for fid in f.fact_ids[:3]:
            tf = fmap.get(fid)
            if not tf:
                continue
            date_tag = f" ({tf.published_at})" if tf.published_at else ""
            if _is_http_url(tf.url):
                src_links.append(
                    f"<a href='{_esc(tf.url)}' style='color:#0b3b3c;text-decoration:underline;'>"
                    f"{_esc(tf.source_name)}{_esc(date_tag)}</a>"
                )
            else:
                src_links.append(
                    f"<span style='color:#475569;'>{_esc(tf.source_name)}{_esc(date_tag)}</span>"
                )
        src_html = " &nbsp;·&nbsp; ".join(src_links) if src_links else "详见事实页"

        subject_pill = (
            f"<span style='display:inline-block;font-size:11px;font-weight:600;color:#475569;"
            f"background:#f1f5f9;padding:2px 8px;border-radius:999px;margin-right:4px;'>{_esc(f.source_subject)}</span>"
            if f.source_subject
            else ""
        )
        pillar_pill = (
            f"<span style='display:inline-block;font-size:10.5px;font-weight:700;color:#0b3b3c;"
            f"background:#e6f4f4;padding:2px 8px;border-radius:999px;margin-right:4px;'>{_esc(f.pillar)}</span>"
            if f.pillar
            else ""
        )
        column_pill = (
            f"<span style='display:inline-block;font-size:10.5px;font-weight:700;color:#92400e;"
            f"background:#fef3c7;padding:2px 8px;border-radius:999px;margin-right:4px;'>{_esc(f.xhs_column)}</span>"
            if f.xhs_column
            else ""
        )
        is_strategy_only = f.seed_eligibility == "strategy_only"
        strategy_pill = (
            "<span style='display:inline-block;font-size:10.5px;font-weight:700;color:#475569;"
            "background:#f1f5f9;border:1px solid #cbd5e1;padding:1px 8px;border-radius:999px;margin-right:4px;'>"
            "仅供策略参考</span>"
            if is_strategy_only
            else ""
        )
        seed_teaser_html = ""
        if (not is_strategy_only) and f.content_seed and f.content_seed.xhs_angle_title:
            jump_part = (
                f" &nbsp;<a href='{_esc(anchor_url)}' style='color:#0b3b3c;font-weight:600;text-decoration:none;'>展开与避坑 →</a>"
                if anchor_url
                else ""
            )
            seed_teaser_html = (
                "<div style='margin:6px 0 4px;padding:6px 10px;background:#f0fdf4;border:1px solid #bbf7d0;"
                "border-radius:6px;font-size:12px;line-height:1.5;color:#14532d;'>"
                f"<strong>小红书选题切口：</strong>{_esc(f.content_seed.xhs_angle_title)}{jump_part}</div>"
            )

        # In compact multi-section mode, render visuals on at most 2 headline findings to keep email airy
        visual_html = ""
        if f.visual and (not compact_mode or visuals_rendered < 2):
            visual_html = _render_visual_email(f.visual)
            if visual_html:
                visuals_rendered += 1

        if compact_mode:
            facts_text = "；".join(b.rstrip("。；") for b in f.what_happened[:2]) + ("。" if f.what_happened else "")
            deep_link = (
                f" &nbsp;|&nbsp; <a href='{_esc(anchor_url)}' style='color:#0b3b3c;font-weight:600;text-decoration:none;'>深度拆解与原声 →</a>"
                if anchor_url
                else ""
            )
            findings_blocks.append(
                "<tr><td style='padding:0 28px 12px;'>"
                "<div style='border:1px solid #e2e8f0;border-radius:9px;padding:14px 16px;background:#ffffff;'>"
                "<div style='margin-bottom:6px;'>"
                f"<span style='display:inline-block;font-size:10.5px;font-weight:700;color:{fg};background:{bg};"
                f"padding:2px 8px;border-radius:999px;margin-right:6px;'>0{idx} · {label}</span>"
                f"{strategy_pill}{pillar_pill}{column_pill}{subject_pill}"
                "</div>"
                f"<div style='font-size:15.5px;font-weight:700;color:#0f172a;line-height:1.4;margin-bottom:7px;'>{_esc(f.headline)}</div>"
                f"<div style='font-size:13px;line-height:1.6;color:#334155;margin-bottom:8px;'>{_esc(facts_text)}</div>"
                + visual_html
                + f"<div style='margin:8px 0 6px;padding:8px 12px;background:#fffbeb;border-left:3px solid #d99b00;border-radius:0 6px 6px 0;font-size:12.5px;line-height:1.55;color:#1e293b;'>"
                f"<strong style='color:#92400e;'>对 {_esc(_brand_short(brief))} 启示：</strong>{_esc(f.brand_relevance)}</div>"
                + seed_teaser_html
                + f"<div style='font-size:11.5px;color:#64748b;margin-top:6px;'>出处：{src_html}{deep_link}</div>"
                + "</div></td></tr>"
            )
        else:
            bullets_html = "".join(
                f"<li style='margin:5px 0;font-size:13.5px;line-height:1.65;color:#1e293b;'>{_esc(b)}</li>"
                for b in f.what_happened
            )
            jump_btn = (
                f"<div style='margin-top:12px;'>"
                f"<a href='{_esc(anchor_url)}' style='display:inline-block;font-size:12px;font-weight:600;"
                f"color:#0b3b3c;background:#eef6f6;border:1px solid #cce3e3;padding:6px 12px;"
                f"border-radius:6px;text-decoration:none;'>查看本条图表拆解与信息源清单 →</a></div>"
                if anchor_url
                else ""
            )
            findings_blocks.append(
                "<tr><td style='padding:0 28px 20px;'>"
                "<div style='border:1px solid #e2e8f0;border-radius:10px;padding:20px 22px;background:#ffffff;'>"
                "<div style='margin-bottom:8px;'>"
                f"<span style='display:inline-block;font-size:11px;font-weight:700;color:{fg};background:{bg};"
                f"padding:2px 9px;border-radius:999px;margin-right:6px;'>0{idx} · {label}</span>"
                f"{strategy_pill}{pillar_pill}{column_pill}{subject_pill}"
                "</div>"
                f"<div style='font-size:17px;font-weight:700;color:#0f172a;line-height:1.4;margin-bottom:10px;'>{_esc(f.headline)}</div>"
                f"<ul style='margin:0 0 10px 18px;padding:0;'>{bullets_html}</ul>"
                + (
                    f"<div style='font-size:13px;line-height:1.65;color:#334155;margin:8px 0;'>"
                    f"<strong style='color:#0b3b3c;'>亮点机制：</strong>{_esc(f.highlight_mechanism)}</div>"
                    if f.highlight_mechanism
                    else ""
                )
                + visual_html
                + f"<div style='margin:12px 0 8px;padding:11px 14px;background:#fffbeb;border-left:3px solid #d99b00;border-radius:0 6px 6px 0;font-size:13px;line-height:1.65;color:#1e293b;'>"
                f"<strong style='color:#92400e;'>对 {_esc(_brand_short(brief))} 启示：</strong>{_esc(f.brand_relevance)}</div>"
                + seed_teaser_html
                + (
                    f"<div style='font-size:12px;line-height:1.55;color:#475569;margin-top:6px;'>"
                    f"<strong>可讨论问题：</strong>{_esc(f.discussion_question)}</div>"
                    if f.discussion_question
                    else ""
                )
                + f"<div style='font-size:11.5px;color:#94a3b8;margin-top:6px;'>口径边界：{_esc(f.boundary)}</div>"
                + f"<div style='font-size:11.5px;color:#64748b;margin-top:8px;'>信息源：{src_html}</div>"
                + jump_btn
                + "</div></td></tr>"
            )

    if not findings_blocks:
        findings_blocks.append(
            "<tr><td style='padding:0 28px 18px;'>"
            "<div style='border:1px dashed #cbd5e1;border-radius:8px;padding:16px;color:#475569;font-size:14px;'>"
            "本期未出现满足门槛的新增判断（宁缺毋滥）。"
            "</div></td></tr>"
        )

    cta_block = (
        "<tr><td style='padding:4px 28px 22px;text-align:center;'>"
        f"<a href='{_esc(base_url)}' style='display:inline-block;background:#0b3b3c;color:#ffffff;"
        "font-size:14px;font-weight:600;padding:12px 24px;border-radius:7px;text-decoration:none;'>"
        "打开完整只读报告页（图表拆解 · 精选原声 · 信息源清单）</a>"
        "</td></tr>"
        if base_url
        else ""
    )

    studio_cta_footer_html = (
        "<div style='margin-bottom:12px;'>"
        f"<a href='{_esc(brief.studio_url)}' style='display:inline-block;background:#d99b00;color:#ffffff;"
        "font-size:13.5px;font-weight:700;padding:10px 20px;border-radius:7px;text-decoration:none;'>"
        "去永明内容工作台直接开工 →</a>"
        "</div>"
        if _is_http_url(brief.studio_url)
        else ""
    )

    archive_link_html = (
        "<div style='margin-bottom:8px;'>"
        f"<a href='{_esc(brief.archive_url)}' style='color:#0b3b3c;font-weight:700;text-decoration:underline;'>"
        "打开历史简报与选题归档库（按支柱/栏目/可发状态筛选）→</a>"
        "</div>"
        if _is_http_url(brief.archive_url)
        else ""
    )

    reply_footer = (
        f"{studio_cta_footer_html}"
        f"{archive_link_html}"
        "<div style='margin-bottom:6px;'>"
        "<strong>直接回复本邮件即可调整下期方向</strong>（例如拓宽维度、追问某一趋势或切换重点人群）。"
        "</div>"
        if internal_mode
        else f"{studio_cta_footer_html}{archive_link_html}"
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:20px 10px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif;color:#1e293b;">
<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
  <tr><td style="height:5px;background:linear-gradient(90deg,#0b3b3c 0%,#d99b00 100%);"></td></tr>
  <tr><td style="padding:24px 28px 14px;">
    <div style="font-size:11px;letter-spacing:0.08em;text-transform:uppercase;color:#64748b;font-weight:700;">
      YGGBi Strategy Intelligence &nbsp;·&nbsp; {_esc(brief.generated_at[:10])}
    </div>
    <h1 style="margin:6px 0 8px;font-size:22px;line-height:1.35;color:#0b3b3c;">
      {_esc(brief.display_name)} · {_esc(_edition_heading(brief))}
    </h1>
    <div style="font-size:12px;color:#64748b;line-height:1.5;">
      {_esc(brief.scope_line)}
    </div>
  </td></tr>

  {banner_html}

  <tr><td style="padding:0 28px 18px;">
    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:15px 18px;">
      <div style="font-size:11.5px;font-weight:700;color:#0b3b3c;letter-spacing:0.04em;margin-bottom:5px;">本期核心判断</div>
      <div style="font-size:14.5px;line-height:1.65;color:#0f172a;font-weight:500;">{_esc(brief.executive_summary)}</div>
      <div style="font-size:12px;line-height:1.55;color:#64748b;margin-top:8px;padding-top:8px;border-top:1px dashed #cbd5e1;">
        {_esc(brief.delta_vs_previous)}
      </div>
    </div>
  </td></tr>

  {"".join(findings_blocks)}
  {cta_block}

  <tr><td style="padding:14px 28px 22px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;line-height:1.6;color:#64748b;">
    {reply_footer}
    <div style="font-size:11px;color:#94a3b8;">
      YGGBi Strategy Intelligence · 仅基于公开可核查信息源编制，原文出处均可在报告页逐条核验。
    </div>
  </td></tr>
</table>
</body></html>"""


def render_email_text(brief: BriefPackage) -> str:
    brand_label = _brand_short(brief)
    lines = [
        f"{brief.display_name} · {_edition_heading(brief)} ({brief.generated_at[:10]})",
        f"{brief.scope_line}",
        "",
    ]
    lines.append(f"【本期核心判断】{brief.executive_summary}\n")
    cur_sec = None
    for idx, f in enumerate(brief.findings, start=1):
        if f.section and f.section != cur_sec:
            cur_sec = f.section
            lines.append(f"=== {cur_sec} ===")
        is_strategy_only = f.seed_eligibility == "strategy_only"
        tags = [t for t in (("仅供策略参考" if is_strategy_only else ""), f.pillar, f.xhs_column, f.source_subject) if t]
        tag_str = " | ".join(tags)
        lines.append(f"{idx}. [{tag_str}] {f.headline}")
        for b in f.what_happened:
            lines.append(f"   - {b}")
        lines.append(f"   对 {brand_label} 启示：{f.brand_relevance}")
        if (not is_strategy_only) and f.content_seed and f.content_seed.xhs_angle_title:
            lines.append(f"   小红书选题切口：{f.content_seed.xhs_angle_title}")
        lines.append("")
    if brief.evidence_url:
        lines.append(f"完整只读报告页：{brief.evidence_url}")
    if _is_http_url(brief.studio_url):
        lines.append(f"去永明内容工作台直接开工 → {brief.studio_url}")
    if _is_http_url(brief.archive_url):
        lines.append(f"历史简报与选题归档库：{brief.archive_url}")
    lines.append("")
    lines.append("直接回复本邮件即可调整下期方向。")
    return "\n".join(lines)


def _render_source_list_and_quotes(f_ids: list[str], takeaways: dict[str, str], fmap: dict[str, TextFact]) -> str:
    """Render clean source list for web articles + curated excerpts for social, podcast, and book cards."""
    source_rows: list[str] = []
    social_cards: list[str] = []

    for fid in f_ids:
        tf = fmap.get(fid)
        if not tf:
            continue
        one_liner = takeaways.get(fid) or tf.content[:80].replace("\n", " ")
        date_str = tf.published_at or "—"
        title_html = (
            f"<a href='{_esc(tf.url)}' target='_blank' rel='noopener noreferrer'>{_esc(tf.title)} ↗</a>"
            if _is_http_url(tf.url)
            else f"<span class='src-plain-title'>{_esc(tf.title)}</span>"
        )
        source_rows.append(
            "<li>"
            f"<div class='src-top'><span class='src-site'>{_esc(tf.source_name)}</span>"
            f"<span class='src-date'>{_esc(date_str)}</span>"
            f"{title_html}</div>"
            f"<div class='src-note'>{_esc(one_liner)}</div>"
            "</li>"
        )
        # Expand structured excerpts for social posts (XHS/Douyin), podcast Shownotes/Digest, and Book cards
        is_podcast_shownotes = tf.content_level == "podcast_shownotes" or (
            tf.source_name.startswith("播客") and tf.content_level != "podcast_transcript_digest"
        )
        is_podcast_digest = tf.content_level == "podcast_transcript_digest"
        is_book_card = tf.content_level == "book_card"
        is_social = tf.connector in ("justone_xhs", "justone_douyin") and (tf.comments or tf.content_level == "full_body")

        if is_social or ((is_podcast_shownotes or is_podcast_digest or is_book_card) and tf.content):
            m = tf.metrics or {}
            if is_social and m:
                pill = f"<span class='pill'>赞 {m.get('likes', 0)} · 藏 {m.get('collects', 0)} · 评 {m.get('comments', 0)}</span>"
            elif is_podcast_digest:
                pill = "<span class='pill'>播客全文精炼</span>"
            elif is_book_card:
                pill = "<span class='pill'>精选书单</span>"
            elif is_podcast_shownotes:
                pill = "<span class='pill'>播客 Shownotes</span>"
            else:
                pill = ""

            quote_items = []
            for c in tf.comments[:4]:
                quote_items.append(
                    f"<li><strong>{_esc(c.get('author'))}</strong>"
                    f"<span class='muted'>（赞 {int(c.get('likes') or 0)}）</span>：{_esc(c.get('content'))}</li>"
                )
            max_len = 600 if (is_podcast_digest or is_book_card) else (360 if is_podcast_shownotes else 220)
            excerpt = tf.content[:max_len].replace("\n", " ") + ("…" if len(tf.content) > max_len else "")
            head_title = (
                f"<a href='{_esc(tf.url)}' target='_blank' rel='noopener noreferrer'>{_esc(tf.title)} ↗</a>"
                if _is_http_url(tf.url)
                else f"<span>{_esc(tf.title)}</span>"
            )
            social_cards.append(
                "<div class='quote-card'>"
                f"<div class='q-head'><strong>{_esc(tf.source_name)}</strong> · "
                f"{head_title} {pill}</div>"
                f"<div class='q-excerpt'>“{_esc(excerpt)}”</div>"
                + (f"<ul class='q-cmts'>{''.join(quote_items)}</ul>" if quote_items else "")
                + "</div>"
            )

    parts: list[str] = []
    if social_cards:
        parts.append(f"<div class='sub-label'>社媒 / 播客 / 书单精选摘录</div>{''.join(social_cards)}")
    if source_rows:
        parts.append(f"<div class='sub-label'>信息源清单（{len(source_rows)} 条）</div><ul class='src-list'>{''.join(source_rows)}</ul>")
    return "".join(parts)


def render_evidence_html(brief: BriefPackage) -> str:
    """Render clean, executive-grade read-only presentation web page (ZERO ops/cost/guidelines/raw-text clutter)."""
    fmap = brief.fact_map()

    finding_sections: list[str] = []
    cur_ev_sec = None
    for idx, f in enumerate(brief.findings, start=1):
        if f.section and f.section != cur_ev_sec:
            cur_ev_sec = f.section
            finding_sections.append(
                f"<div style='margin:22px 0 10px;padding:6px 12px;border-left:4px solid var(--brand);"
                f"font-size:15px;font-weight:800;color:var(--brand);background:#eef6f6;border-radius:0 8px 8px 0;'>"
                f"{_esc(cur_ev_sec)}</div>"
            )
        label, fg, bg = CLAIM_LABELS.get(f.claim_type, ("观察", "#334155", "#f1f5f9"))
        bullets = "".join(f"<li>{_esc(b)}</li>" for b in f.what_happened)
        visual_html = _render_visual_web(f.visual)
        sources_html = _render_source_list_and_quotes(f.fact_ids, f.source_takeaways, fmap)
        is_strategy_only = f.seed_eligibility == "strategy_only"
        strategy_tag = "<span class='pill pill-strategy'>仅供策略参考</span>" if is_strategy_only else ""
        subj = f"<span class='pill'>{_esc(f.source_subject)}</span>" if f.source_subject else ""
        pillar_tag = f"<span class='pill pill-pillar'>{_esc(f.pillar)}</span>" if f.pillar else ""
        col_tag = f"<span class='pill pill-col'>{_esc(f.xhs_column)}</span>" if f.xhs_column else ""
        horizon_tag = f"<span class='pill pill-horizon'>{_esc(f.horizon)}</span>" if f.horizon else ""
        seed_card_html = ""
        if (not is_strategy_only) and f.content_seed and (
            f.content_seed.xhs_angle_title or f.content_seed.expansion_lines or f.content_seed.compliance_pitfall
        ):
            exp_lis = "".join(f"<li>{_esc(line)}</li>" for line in f.content_seed.expansion_lines)
            pitfall_html = (
                f"<div class='seed-pitfall'><strong>合规避坑：</strong>{_esc(f.content_seed.compliance_pitfall)}</div>"
                if f.content_seed.compliance_pitfall
                else ""
            )
            seed_card_html = (
                "<div class='seed-card'>"
                "<div class='seed-kicker'>小红书选题种子</div>"
                f"<div class='seed-title'>{_esc(f.content_seed.xhs_angle_title)}</div>"
                + (f"<ul class='seed-lines'>{exp_lis}</ul>" if exp_lis else "")
                + pitfall_html
                + "</div>"
            )
        finding_sections.append(
            f"<section id='{_esc(f.finding_id)}' class='finding-sec'>"
            f"<div class='sec-head'><span class='badge' style='color:{fg};background:{bg};'>0{idx} · {label}</span>{strategy_tag}{pillar_tag}{col_tag}{subj}{horizon_tag}</div>"
            f"<h2>{_esc(f.headline)}</h2>"
            f"<ul class='bullets'>{bullets}</ul>"
            + (
                f"<div class='mech'><strong>亮点机制：</strong>{_esc(f.highlight_mechanism)}</div>"
                if f.highlight_mechanism
                else ""
            )
            + visual_html
            + f"<div class='callout'><strong>对 {_esc(_brand_short(brief))} 启示：</strong>{_esc(f.brand_relevance)}</div>"
            + seed_card_html
            + f"<div class='meta-grid'>"
            + f"<div><strong>可讨论问题：</strong>{_esc(f.discussion_question or '—')}</div>"
            + f"<div><strong>口径边界：</strong>{_esc(f.boundary)}</div>"
            + f"</div>"
            + sources_html
            + "</section>"
        )

    # Optional deterministic dataset visualization card
    metrics_blocks: list[str] = []
    for m in brief.metric_facts:
        ths = "".join(f"<th>{_esc(c)}</th>" for c in m.columns)
        trs = "".join(
            "<tr>" + "".join(f"<td>{_esc(r.get(c, ''))}</td>" for c in m.columns) + "</tr>"
            for r in m.rows
        )
        metrics_blocks.append(
            f"<section class='card'><h3>{_esc(m.title)}</h3>"
            f"<div class='muted' style='margin-bottom:10px;'>{_esc(m.window)} · {_esc(m.methodology)}</div>"
            f"<div class='table-wrap'><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div></section>"
        )

    # Bottom collapsible raw source index + CSV export (for internal analysts building slides)
    export_rows = [
        {
            "id": tf.fact_id,
            "source": tf.source_name,
            "date": tf.published_at,
            "title": tf.title,
            "url": tf.url,
            "likes": tf.metrics.get("likes", ""),
            "comments": tf.metrics.get("comments", ""),
        }
        for tf in brief.text_facts
    ]
    export_json = json.dumps(export_rows, ensure_ascii=False).replace("</", "<\\/")
    all_rows_html = "".join(
        f"<tr data-row='{_esc((tf.title + ' ' + tf.source_name + ' ' + tf.published_at).lower())}'>"
        f"<td>{_esc(tf.source_name)}</td>"
        f"<td>{_esc(tf.published_at or '—')}</td>"
        + (
            f"<td><a href='{_esc(tf.url)}' target='_blank' rel='noopener noreferrer'>{_esc(tf.title)} ↗</a></td>"
            if _is_http_url(tf.url)
            else f"<td><span>{_esc(tf.title)}</span></td>"
        )
        + "</tr>"
        for tf in brief.text_facts
    )
    header_action_links: list[str] = []
    if _is_http_url(brief.studio_url):
        header_action_links.append(
            f"<a class='studio-cta' href='{_esc(brief.studio_url)}' target='_blank' rel='noopener noreferrer'>去永明内容工作台直接开工 →</a>"
        )
    if _is_http_url(brief.archive_url):
        header_action_links.append(
            f"<a class='archive-link' href='{_esc(brief.archive_url)}'>← 历史简报与选题归档库</a>"
        )
    archive_header_pill = (
        f"<div class='header-actions'>{''.join(header_action_links)}</div>"
        if header_action_links
        else ""
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive">
<title>{_esc(brief.display_name)} · {_esc(_edition_heading(brief))} ({_esc(brief.generated_at[:10])})</title>
<style>
*{{box-sizing:border-box}}
:root{{--bg:#f4f6f8;--card:#fff;--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--brand:#0b3b3c;--gold:#d99b00}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.68 -apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif}}
.top-bar{{height:5px;background:linear-gradient(90deg,var(--brand),var(--gold))}}
main{{max-width:920px;margin:0 auto;padding:28px 18px 64px}}
header{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:26px 28px;margin-bottom:20px}}
.kicker{{font-size:11.5px;font-weight:700;letter-spacing:.08em;color:var(--muted);text-transform:uppercase}}
h1{{margin:6px 0 8px;font-size:26px;color:var(--brand);line-height:1.3}}
h2{{margin:6px 0 12px;font-size:20px;color:#0f172a;line-height:1.35}}
h3{{margin:0 0 8px;font-size:16px;color:var(--brand)}}
.meta-row{{font-size:13px;color:var(--muted);margin-top:4px}}
.summary-box{{background:#f8fafc;border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin-top:16px}}
.nav-pills{{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}}
.nav-pills a{{font-size:13px;padding:6px 13px;border-radius:999px;background:#eef6f6;color:var(--brand);text-decoration:none;font-weight:600}}
.nav-pills a:hover{{background:#dceeee}}
.finding-sec,.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:24px 26px;margin-bottom:20px}}
.sec-head{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px}}
.badge{{display:inline-block;font-size:11.5px;font-weight:700;padding:3px 10px;border-radius:999px;white-space:nowrap}}
.pill{{display:inline-block;font-size:11.5px;padding:2px 9px;border-radius:999px;background:#f1f5f9;color:#475569;font-weight:600}}
.pill-pillar{{background:#e6f4f4;color:var(--brand)}}
.pill-col{{background:#fef3c7;color:#92400e}}
.pill-horizon{{background:#eef2ff;color:#3730a3}}
.pill-strategy{{background:#f1f5f9;color:#475569;border:1px solid #cbd5e1}}
.header-actions{{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:12px}}
.studio-cta{{display:inline-block;font-size:13px;font-weight:700;color:#ffffff;background:var(--gold);padding:6px 15px;border-radius:8px;text-decoration:none}}
.studio-cta:hover{{opacity:.92}}
.archive-link{{display:inline-block;font-size:12.5px;font-weight:700;color:var(--brand);background:#eef6f6;padding:6px 13px;border-radius:999px;text-decoration:none}}
.archive-link:hover{{background:#dceeee}}
.seed-card{{background:#f0fdf4;border:1px solid #bbf7d0;border-left:4px solid #15803d;border-radius:0 9px 9px 0;padding:13px 16px;margin:12px 0 14px}}
.seed-kicker{{font-size:11px;font-weight:700;color:#15803d;letter-spacing:.05em;text-transform:uppercase;margin-bottom:4px}}
.seed-title{{font-size:15px;font-weight:700;color:#14532d;margin-bottom:6px}}
.seed-lines{{margin:0 0 6px;padding-left:18px;font-size:13.5px;color:#1e293b}}
.seed-lines li{{margin:3px 0}}
.seed-pitfall{{font-size:12.5px;color:#92400e;background:#fffbeb;padding:6px 10px;border-radius:6px;margin-top:6px}}
.src-plain-title{{color:#0f172a;font-weight:600}}
.bullets{{margin:0 0 12px;padding-left:20px;font-size:14.5px;color:#1e293b}}
.bullets li{{margin:6px 0}}
.mech{{font-size:14px;color:#334155;margin:10px 0 14px}}
.vis-card{{background:#f8fafc;border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:14px 0 16px}}
.vis-title{{font-size:13.5px;font-weight:700;color:var(--brand)}}
.vis-sub{{font-size:12px;color:var(--muted);margin:2px 0 12px}}
.svg-wrap{{overflow-x:auto;margin-top:8px}}
.steps-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;margin-top:10px}}
.step-card{{background:#fff;border:1px solid var(--line);border-radius:8px;padding:12px 14px}}
.step-top{{display:flex;align-items:center;gap:6px;margin-bottom:6px}}
.step-num{{width:20px;height:20px;border-radius:999px;background:var(--brand);color:#fff;font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center}}
.step-stage{{font-size:11px;font-weight:700;color:#b45309;background:#fef3c7;padding:1px 7px;border-radius:4px}}
.step-label{{font-size:13.5px;font-weight:700;color:#0f172a;margin-bottom:4px}}
.step-detail{{font-size:12.5px;color:#475569;line-height:1.5}}
.callout{{background:#fffbeb;border-left:4px solid var(--gold);padding:12px 16px;border-radius:0 8px 8px 0;font-size:14px;margin:14px 0}}
.meta-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;font-size:13px;color:#475569;margin:12px 0 16px;padding-top:10px;border-top:1px dashed var(--line)}}
.sub-label{{font-size:12px;font-weight:700;color:var(--muted);letter-spacing:.05em;margin:16px 0 8px}}
.src-list{{list-style:none;margin:0;padding:0;display:grid;gap:8px}}
.src-list li{{padding:10px 14px;border:1px solid var(--line);border-radius:8px;background:#fcfcfd}}
.src-top{{display:flex;gap:8px;flex-wrap:wrap;align-items:baseline;font-size:13.5px}}
.src-site{{font-size:11.5px;font-weight:700;color:var(--brand);background:#eef6f6;padding:1px 7px;border-radius:4px}}
.src-date{{font-size:12px;color:var(--muted)}}
.src-top a{{color:#0f172a;font-weight:600;text-decoration:none}}
.src-top a:hover{{color:var(--brand);text-decoration:underline}}
.src-note{{font-size:12.5px;color:#475569;margin-top:4px}}
.quote-card{{border:1px solid #d1fae5;background:#f0fdf4;border-radius:9px;padding:12px 15px;margin-bottom:10px}}
.q-head{{font-size:13px;margin-bottom:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center}}
.q-head a{{color:#0b3b3c;font-weight:600;text-decoration:none}}
.q-excerpt{{font-size:13px;color:#1e293b;margin-bottom:6px}}
.q-cmts{{margin:0;padding-left:18px;font-size:12.5px;color:#334155}}
.q-cmts li{{margin:3px 0}}
details.drawer{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 20px;margin-top:16px}}
details.drawer summary{{cursor:pointer;font-size:14px;font-weight:700;color:var(--brand);list-style:none}}
.toolbar{{display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;margin:14px 0 10px}}
input[type=search]{{padding:7px 12px;border:1px solid #cbd5e1;border-radius:7px;font-size:13px;min-width:220px}}
button.btn{{background:var(--brand);color:#fff;border:none;padding:8px 14px;border-radius:7px;font-size:13px;font-weight:600;cursor:pointer}}
.table-wrap{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{background:#eef6f6;font-weight:700;color:var(--brand);white-space:nowrap}}
.matrix-tbl{{background:#fff;border:1px solid var(--line);border-radius:8px;overflow:hidden}}
.muted{{color:var(--muted);font-size:12.5px}}
footer{{text-align:center;font-size:12px;color:var(--muted);margin-top:26px}}
</style>
</head>
<body>
<div class="top-bar"></div>
<main>
  <header>
    <div class="kicker">YGGBi Strategy Intelligence &nbsp;·&nbsp; {_esc(brief.generated_at[:10])}</div>
    <h1>{_esc(brief.display_name)} · {_esc(_edition_heading(brief))}</h1>
    <div class="meta-row">{_esc(brief.scope_line)}</div>
    {archive_header_pill}
    <div class="summary-box">
      <div style="font-size:15px;font-weight:600;color:#0f172a;">{_esc(brief.executive_summary)}</div>
      <div class="muted" style="margin-top:6px;">{_esc(brief.delta_vs_previous)}</div>
    </div>
    <div class="nav-pills">
      {"".join(f"<a href='#{_esc(f.finding_id)}'>0{i} · {_esc(f.headline[:16])}</a>" for i, f in enumerate(brief.findings, 1))}
    </div>
  </header>

  {"".join(finding_sections)}
  {"".join(metrics_blocks)}

  <details class="drawer">
    <summary>▾ 展开本期全部公开信息源索引与 CSV 导出（共 {len(brief.text_facts)} 条，供内部团队引用）</summary>
    <div class="toolbar">
      <input id="factFilter" type="search" placeholder="筛选来源或标题..." oninput="filterRows()">
      <button class="btn" type="button" onclick="downloadCsv()">导出 CSV 清单</button>
    </div>
    <div class="table-wrap">
      <table id="factTable">
        <thead><tr><th>来源</th><th>日期</th><th>标题与原文链接</th></tr></thead>
        <tbody>{all_rows_html}</tbody>
      </table>
    </div>
  </details>

  <footer>YGGBi Strategy Intelligence · 只读报告快照（noindex） · 仅基于公开可核查信息源编制</footer>
</main>
<script>
const EXPORT_ROWS = {export_json};
function filterRows() {{
  const q = (document.getElementById('factFilter').value || '').trim().toLowerCase();
  document.querySelectorAll('#factTable tbody tr').forEach(tr => {{
    const txt = tr.getAttribute('data-row') || '';
    tr.style.display = (!q || txt.includes(q)) ? '' : 'none';
  }});
}}
function downloadCsv() {{
  if (!EXPORT_ROWS.length) return;
  const cols = Object.keys(EXPORT_ROWS[0]);
  const esc = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
  const lines = [cols.map(esc).join(',')];
  EXPORT_ROWS.forEach(r => lines.push(cols.map(c => esc(r[c])).join(',')));
  const blob = new Blob(['\\uFEFF' + lines.join('\\n')], {{type: 'text/csv;charset=utf-8;'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = '{_esc(brief.project_id)}-{_esc(brief.issue_id)}-sources.csv';
  a.click();
}}
</script>
</body></html>"""
