"""Incremental self-contained HTML archive & machine-readable seed exports (`seeds_latest.json` / `seeds_YYYYMM.json`).

Strictly zero reader-facing ops leakage:
- Excludes `connector_statuses`, `llm_meta`, `profile_rev`, `round_label`, `active_guidelines`,
  raw `TextFact.content`, and raw email addresses.
- Uses atomic `.tmp` + `os.replace()` for all local exports and shares `delivery.publish_archive_page()`
  for atomic static HTML publishing.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
from typing import Any

from . import delivery as brief_delivery
from .deep_sources import rebuild_deep_sources
from .models import BriefPackage, load_memory, load_profile, now_cst_iso
from .synthesizer import classify_seed_eligibility

SCHEMA_VERSION = "1.0"
LATEST_SEEDS_LIMIT = 40


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _is_http_url(url: Any) -> bool:
    return str(url or "").strip().startswith(("http://", "https://"))


def _safe_claimer_label(raw: Any) -> str:
    """Strip email domain from claimer identifier so exports/archive never expose raw email addresses."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "@" in s:
        local = s.split("@", 1)[0].strip()
        return local or "member"
    return s


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path


def _load_issue_briefs(pdir: Path) -> list[BriefPackage]:
    issues_dir = pdir / "issues"
    if not issues_dir.is_dir():
        return []
    briefs: list[BriefPackage] = []
    for bf_path in issues_dir.glob("*/brief.json"):
        try:
            raw = json.loads(bf_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        brief = BriefPackage.from_dict(raw)
        if not brief.issue_id:
            brief.issue_id = bf_path.parent.name
        briefs.append(brief)
    briefs.sort(key=lambda b: (b.generated_at or "", b.issue_id or ""), reverse=True)
    return briefs


def build_seed_records(
    pdir: Path,
    *,
    briefs: list[BriefPackage] | None = None,
    seed_claims: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build flat, reader-safe seed records from all stored issues merged with live claim state."""
    loaded_briefs = briefs if briefs is not None else _load_issue_briefs(pdir)
    if seed_claims is None:
        memory = load_memory(pdir)
        claims_map = memory.get("seed_claims") if isinstance(memory.get("seed_claims"), dict) else {}
    else:
        claims_map = seed_claims

    records: list[dict[str, Any]] = []
    for brief in loaded_briefs:
        fmap = brief.fact_map()
        date_str = (brief.generated_at or "")[:10]
        ed_title = (brief.edition_title or "市场与策略简报").strip()
        base_ev_url = (brief.evidence_url or "").strip()

        for finding in brief.findings:
            seed_id = f"{brief.issue_id}:{finding.finding_id}"
            ev_url = f"{base_ev_url}#{finding.finding_id}" if _is_http_url(base_ev_url) else ""

            sources: list[dict[str, Any]] = []
            for fid in finding.fact_ids:
                tf = fmap.get(fid)
                if not tf:
                    continue
                one_liner = (finding.source_takeaways or {}).get(fid) or ""
                sources.append(
                    {
                        "fact_id": fid,
                        "source_name": tf.source_name,
                        "title": tf.title,
                        "url": tf.url if _is_http_url(tf.url) else "",
                        "published_at": tf.published_at,
                        "one_liner": one_liner,
                    }
                )

            raw_claim = claims_map.get(seed_id) if isinstance(claims_map.get(seed_id), dict) else {}
            claim_status = str(raw_claim.get("status") or "unclaimed").strip().lower()
            if claim_status != "claimed":
                claim_obj = {
                    "status": "unclaimed",
                    "claimed_by": "",
                    "claimed_at": "",
                    "note": "",
                }
            else:
                claim_obj = {
                    "status": "claimed",
                    "claimed_by": _safe_claimer_label(raw_claim.get("claimed_by")),
                    "claimed_at": str(raw_claim.get("claimed_at") or ""),
                    "note": str(raw_claim.get("note") or ""),
                }

            eligibility = classify_seed_eligibility(finding, declared=finding.seed_eligibility)
            if eligibility == "strategy_only" or finding.content_seed is None:
                seed_obj = {
                    "xhs_angle_title": "",
                    "expansion_lines": [],
                    "compliance_pitfall": "",
                }
            else:
                seed_obj = finding.content_seed.to_dict()

            records.append(
                {
                    "seed_id": seed_id,
                    "issue_id": brief.issue_id,
                    "date": date_str,
                    "edition": brief.edition or "",
                    "edition_title": ed_title,
                    "evidence_url": ev_url,
                    "section": finding.section,
                    "pillar": finding.pillar,
                    "xhs_column": finding.xhs_column,
                    "seed_eligibility": eligibility,
                    "claim_type": finding.claim_type,
                    "source_subject": finding.source_subject,
                    "headline": finding.headline,
                    "what_happened": list(finding.what_happened),
                    "highlight_mechanism": finding.highlight_mechanism,
                    "brand_relevance": finding.brand_relevance,
                    "horizon": finding.horizon,
                    "boundary": finding.boundary,
                    "discussion_question": finding.discussion_question,
                    "content_seed": seed_obj,
                    "sources": sources,
                    "claim": claim_obj,
                }
            )
    return records


def build_seeds_payload(
    *,
    project_id: str,
    display_name: str,
    window: str,
    seeds: list[dict[str, Any]],
    archive_url: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "project_id": project_id,
        "display_name": display_name,
        "window": window,
        "updated_at": now_cst_iso(),
        "archive_url": archive_url if _is_http_url(archive_url) else "",
        "seeds": seeds,
    }


def render_archive_html(
    *,
    project_id: str,
    display_name: str,
    seeds: list[dict[str, Any]],
    updated_at: str | None = None,
) -> str:
    """Render self-contained filterable archive HTML (`noindex,nofollow,noarchive`, zero ops leakage)."""
    ts = updated_at or now_cst_iso()
    # Embed sanitized JSON safely (prevent </script> injection)
    safe_records = []
    for s in seeds:
        safe_records.append(
            {
                "seed_id": s.get("seed_id") or "",
                "date": s.get("date") or "",
                "month": (s.get("date") or "")[:7],
                "edition_title": s.get("edition_title") or "市场与策略简报",
                "evidence_url": s.get("evidence_url") or "",
                "section": s.get("section") or "",
                "pillar": s.get("pillar") or "",
                "xhs_column": s.get("xhs_column") or "",
                "seed_eligibility": s.get("seed_eligibility") or classify_seed_eligibility(s),
                "source_subject": s.get("source_subject") or "",
                "headline": s.get("headline") or "",
                "what_happened": s.get("what_happened") or [],
                "brand_relevance": s.get("brand_relevance") or "",
                "horizon": s.get("horizon") or "",
                "content_seed": s.get("content_seed") or {},
                "claim": s.get("claim") or {"status": "unclaimed", "claimed_by": "", "claimed_at": "", "note": ""},
            }
        )
    data_json = json.dumps(safe_records, ensure_ascii=False).replace("</", "<\\/")

    pillars = sorted({r["pillar"] for r in safe_records if r["pillar"]})
    columns = sorted({r["xhs_column"] for r in safe_records if r["xhs_column"]})
    months = sorted({r["month"] for r in safe_records if r["month"]}, reverse=True)
    editions = sorted({r["edition_title"] for r in safe_records if r["edition_title"]})

    def _opts(vals: list[str], all_label: str) -> str:
        return f"<option value=''>{_esc(all_label)}</option>" + "".join(
            f"<option value='{_esc(v)}'>{_esc(v)}</option>" for v in vals
        )

    claimed_cnt = sum(1 for r in safe_records if (r.get("claim") or {}).get("status") == "claimed")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive">
<title>{_esc(display_name)} · 历史简报与选题归档库</title>
<style>
*{{box-sizing:border-box}}
:root{{--bg:#f4f6f8;--card:#fff;--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--brand:#0b3b3c;--gold:#d99b00}}
body{{margin:0;background:var(--bg);color:var(--ink);font:14.5px/1.65 -apple-system,BlinkMacSystemFont,'PingFang SC','Segoe UI',sans-serif}}
.top-bar{{height:5px;background:linear-gradient(90deg,var(--brand),var(--gold))}}
main{{max-width:1040px;margin:0 auto;padding:24px 18px 64px}}
header{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px 26px;margin-bottom:18px}}
.kicker{{font-size:11.5px;font-weight:700;letter-spacing:.08em;color:var(--muted);text-transform:uppercase}}
h1{{margin:6px 0 6px;font-size:24px;color:var(--brand)}}
.stats{{font-size:13px;color:var(--muted)}}
.filters{{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:16px}}
select,input[type=search]{{width:100%;padding:8px 10px;border:1px solid #cbd5e1;border-radius:8px;font-size:13px;background:#fff;color:var(--ink)}}
.cards{{display:grid;gap:14px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px}}
.card-head{{display:flex;gap:7px;flex-wrap:wrap;align-items:center;margin-bottom:8px}}
.pill{{display:inline-block;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;background:#f1f5f9;color:#475569}}
.pill-pillar{{background:#e6f4f4;color:var(--brand)}}
.pill-col{{background:#fef3c7;color:#92400e}}
.pill-ed{{background:#eff6ff;color:#1d4ed8}}
.pill-claimed{{background:#dcfce7;color:#15803d}}
.pill-open{{background:#f1f5f9;color:#64748b}}
.pill-publishable{{background:#ecfdf5;color:#047857}}
.pill-strategy{{background:#f1f5f9;color:#475569;border:1px solid #cbd5e1}}
.card h2{{margin:4px 0 8px;font-size:17px;color:#0f172a;line-height:1.4}}
.card h2 a{{color:inherit;text-decoration:none}}
.card h2 a:hover{{color:var(--brand);text-decoration:underline}}
.bullets{{margin:0 0 8px;padding-left:18px;font-size:13.5px;color:#334155}}
.rel{{background:#fffbeb;border-left:3px solid var(--gold);padding:8px 12px;border-radius:0 6px 6px 0;font-size:13px;margin:8px 0}}
.seed{{background:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;padding:10px 12px;margin:8px 0;font-size:13px;color:#14532d}}
.pitfall{{font-size:12px;color:#92400e;margin-top:4px}}
.card-foot{{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;font-size:12px;color:var(--muted);margin-top:8px}}
.card-foot a{{color:var(--brand);font-weight:600;text-decoration:none}}
.empty{{text-align:center;padding:36px;color:var(--muted);background:var(--card);border:1px dashed #cbd5e1;border-radius:12px}}
footer{{text-align:center;font-size:12px;color:var(--muted);margin-top:26px}}
</style>
</head>
<body>
<div class="top-bar"></div>
<main>
  <header>
    <div class="kicker">YGGBi Strategy Intelligence &nbsp;·&nbsp; 只读归档库</div>
    <h1>{_esc(display_name)} · 历史简报与选题归档库</h1>
    <div class="stats">累计收录 <strong id="totalCount">{len(safe_records)}</strong> 条洞察种子 · 已认领 <strong>{claimed_cnt}</strong> 条 · 更新于 {_esc(ts[:16])}</div>
  </header>

  <section class="filters" aria-label="归档筛选器">
    <select id="fEligibility" onchange="render()">
      <option value="publishable_seed">仅看可发选题</option>
      <option value="">含策略参考</option>
    </select>
    <select id="fPillar" onchange="render()">{_opts(pillars, "全部支柱")}</select>
    <select id="fColumn" onchange="render()">{_opts(columns, "全部小红书栏目")}</select>
    <select id="fMonth" onchange="render()">{_opts(months, "全部月份")}</select>
    <select id="fEdition" onchange="render()">{_opts(editions, "全部版本")}</select>
    <select id="fClaim" onchange="render()">
      <option value="">全部认领状态</option>
      <option value="unclaimed">未认领</option>
      <option value="claimed">已认领</option>
    </select>
    <input id="fQuery" type="search" placeholder="搜索标题、切口或关键词..." oninput="render()">
  </section>

  <div id="resultMeta" class="stats" style="margin-bottom:10px;"></div>
  <section id="cards" class="cards"></section>

  <footer>YGGBi Strategy Intelligence · 历史归档快照（noindex） · 仅基于公开可核查信息源编制</footer>
</main>
<script>
const SEEDS = {data_json};
function esc(s) {{
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}}
function render() {{
  const elig = document.getElementById('fEligibility').value;
  const pillar = document.getElementById('fPillar').value;
  const col = document.getElementById('fColumn').value;
  const month = document.getElementById('fMonth').value;
  const ed = document.getElementById('fEdition').value;
  const claim = document.getElementById('fClaim').value;
  const q = (document.getElementById('fQuery').value || '').trim().toLowerCase();

  const list = SEEDS.filter(s => {{
    const sElig = s.seed_eligibility === 'strategy_only' ? 'strategy_only' : 'publishable_seed';
    if (elig && sElig !== elig) return false;
    if (pillar && s.pillar !== pillar) return false;
    if (col && s.xhs_column !== col) return false;
    if (month && s.month !== month) return false;
    if (ed && s.edition_title !== ed) return false;
    const st = (s.claim && s.claim.status === 'claimed') ? 'claimed' : 'unclaimed';
    if (claim && st !== claim) return false;
    if (q) {{
      const hay = [
        s.headline, s.source_subject, s.brand_relevance, s.pillar, s.xhs_column,
        (s.what_happened || []).join(' '),
        (s.content_seed && s.content_seed.xhs_angle_title) || '',
        ((s.content_seed && s.content_seed.expansion_lines) || []).join(' ')
      ].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});

  document.getElementById('resultMeta').textContent = '当前显示 ' + list.length + ' / ' + SEEDS.length + ' 条洞察';
  const box = document.getElementById('cards');
  if (!list.length) {{
    box.innerHTML = "<div class='empty'>当前筛选条件下暂无匹配选题。</div>";
    return;
  }}
  box.innerHTML = list.map(s => {{
    const isStrategy = s.seed_eligibility === 'strategy_only';
    const eligPill = isStrategy
      ? "<span class='pill pill-strategy'>策略参考</span>"
      : "<span class='pill pill-publishable'>可发选题</span>";
    const isClaimed = s.claim && s.claim.status === 'claimed';
    const claimPill = isClaimed
      ? "<span class='pill pill-claimed'>已认领 · " + esc(s.claim.claimed_by || '团队成员') + (s.claim.note ? '（' + esc(s.claim.note) + '）' : '') + "</span>"
      : "<span class='pill pill-open'>未认领</span>";
    const pills = [
      "<span class='pill'>" + esc(s.date) + "</span>",
      eligPill,
      s.edition_title ? "<span class='pill pill-ed'>" + esc(s.edition_title) + "</span>" : "",
      s.pillar ? "<span class='pill pill-pillar'>" + esc(s.pillar) + "</span>" : "",
      s.xhs_column ? "<span class='pill pill-col'>" + esc(s.xhs_column) + "</span>" : "",
      isStrategy ? "" : claimPill
    ].filter(Boolean).join('');
    const titleHtml = s.evidence_url
      ? "<a href='" + esc(s.evidence_url) + "' target='_blank' rel='noopener noreferrer'>" + esc(s.headline) + "</a>"
      : esc(s.headline);
    const bullets = (s.what_happened || []).map(b => "<li>" + esc(b) + "</li>").join('');
    const seedTitle = !isStrategy && s.content_seed && s.content_seed.xhs_angle_title;
    const seedLines = (!isStrategy && s.content_seed && s.content_seed.expansion_lines) || [];
    const pitfall = !isStrategy && s.content_seed && s.content_seed.compliance_pitfall;
    const seedBox = seedTitle
      ? "<div class='seed'><strong>小红书切口：</strong>" + esc(seedTitle)
        + (seedLines.length ? "<div>" + seedLines.map(x => "· " + esc(x)).join("<br>") + "</div>" : "")
        + (pitfall ? "<div class='pitfall'><strong>避坑：</strong>" + esc(pitfall) + "</div>" : "")
        + "</div>"
      : "";
    const jump = s.evidence_url
      ? "<a href='" + esc(s.evidence_url) + "' target='_blank' rel='noopener noreferrer'>打开原期深度报告页 →</a>"
      : "";
    return "<article class='card'>"
      + "<div class='card-head'>" + pills + "</div>"
      + "<h2>" + titleHtml + "</h2>"
      + (bullets ? "<ul class='bullets'>" + bullets + "</ul>" : "")
      + (s.brand_relevance ? "<div class='rel'><strong>品牌启示：</strong>" + esc(s.brand_relevance) + "</div>" : "")
      + seedBox
      + "<div class='card-foot'><span>" + esc(s.section || s.source_subject || '') + (s.horizon ? ' · ' + esc(s.horizon) : '') + "</span>" + jump + "</div>"
      + "</article>";
  }}).join('');
}}
render();
</script>
</body></html>"""


def rebuild_archive_and_exports(
    pdir: Path,
    *,
    publish_web: bool = False,
    verify_public_url: bool = True,
    archive_url: str = "",
    refresh_deep_sources_llm: bool = False,
    podcast_cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Rebuild `exports/seeds_latest.json`, monthly `exports/seeds_YYYYMM.json`, `deep_sources.json`, and `<project_id>-archive.html`."""
    profile = load_profile(pdir)
    project_id = str(profile.get("project_id") or pdir.name)
    display_name = str(profile.get("display_name") or project_id)
    seeds = build_seed_records(pdir)

    exports_dir = pdir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)

    resolved_archive_url = archive_url
    archive_html = render_archive_html(
        project_id=project_id,
        display_name=display_name,
        seeds=seeds,
    )
    local_archive_path = _atomic_write_text(exports_dir / f"{project_id}-archive.html", archive_html, mode=0o644)

    if publish_web:
        resolved_archive_url = brief_delivery.publish_archive_page(
            archive_html,
            project_id,
            verify_public_url=verify_public_url,
        )

    latest_payload = build_seeds_payload(
        project_id=project_id,
        display_name=display_name,
        window="latest",
        seeds=seeds[:LATEST_SEEDS_LIMIT],
        archive_url=resolved_archive_url,
    )
    latest_path = _atomic_write_text(
        exports_dir / "seeds_latest.json",
        json.dumps(latest_payload, ensure_ascii=False, indent=2) + "\n",
        mode=0o644,
    )

    by_month: dict[str, list[dict[str, Any]]] = {}
    for s in seeds:
        ym = (s.get("date") or "")[:7]
        if len(ym) == 7 and ym[4] == "-":
            by_month.setdefault(ym, []).append(s)

    monthly_paths: list[str] = []
    for ym, month_seeds in sorted(by_month.items()):
        ym_compact = ym.replace("-", "")
        m_payload = build_seeds_payload(
            project_id=project_id,
            display_name=display_name,
            window=ym,
            seeds=month_seeds,
            archive_url=resolved_archive_url,
        )
        m_path = _atomic_write_text(
            exports_dir / f"seeds_{ym_compact}.json",
            json.dumps(m_payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o644,
        )
        monthly_paths.append(str(m_path))

    deep_sources_path = rebuild_deep_sources(
        pdir,
        cache_dir=podcast_cache_dir,
        allow_llm=refresh_deep_sources_llm,
    )

    return {
        "project_id": project_id,
        "total_seeds": len(seeds),
        "latest_count": len(latest_payload["seeds"]),
        "latest_json": str(latest_path),
        "monthly_jsons": monthly_paths,
        "deep_sources_json": str(deep_sources_path),
        "local_archive_html": str(local_archive_path),
        "archive_url": resolved_archive_url,
    }
