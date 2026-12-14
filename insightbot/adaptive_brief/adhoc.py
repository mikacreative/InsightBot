"""Lightweight ad-hoc (one-off) multi-platform data collection & optional synthesis."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import secrets
from typing import Any
from zoneinfo import ZoneInfo

from .connectors import CONNECTOR_REGISTRY, _load_dmx_key, _load_justone_token, collect_all
from .connectors_ext import load_vendor_key
from .models import ConnectorStatus, MetricFact, TextFact, now_cst_iso
from .renderer import render_email_text, render_evidence_html
from .synthesizer import synthesize_brief

TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_ADHOC_CONNECTORS: tuple[str, ...] = (
    "justone_xhs",
    "justone_douyin",
    "justone_wechat",
)

CONNECTOR_ALIASES: dict[str, str] = {
    "xhs": "justone_xhs",
    "xiaohongshu": "justone_xhs",
    "douyin": "justone_douyin",
    "dy": "justone_douyin",
    "wechat": "justone_wechat",
    "wx": "justone_wechat",
    "bili": "justone_bilibili",
    "bilibili": "justone_bilibili",
    "commerce": "justone_commerce",
    "ecom": "justone_commerce",
    "jd": "justone_commerce",
    "taobao": "justone_commerce",
    "weibo": "justone_weibo",
    "wb": "justone_weibo",
    "zhihu": "justone_zhihu",
    "zh": "justone_zhihu",
    "tiktok": "justone_tiktok",
    "tt": "justone_tiktok",
    "youtube": "justone_youtube",
    "yt": "justone_youtube",
    "reddit": "justone_reddit",
    "twitter": "justone_twitter",
    "x": "justone_twitter",
    "instagram": "justone_instagram",
    "ig": "justone_instagram",
    "tikhub": "tikhub_social",
    "rnote": "rnote_xhs",
    "jzl": "jzl_wechat",
    "rss": "rss",
    "web": "web_search",
    "qiangua": "qiangua",
}

CONNECTOR_PRIMARY_ALIAS: dict[str, str] = {
    "justone_xhs": "xhs",
    "justone_douyin": "douyin",
    "justone_wechat": "wechat",
    "justone_bilibili": "bili",
    "justone_commerce": "commerce",
    "justone_weibo": "weibo",
    "justone_zhihu": "zhihu",
    "justone_tiktok": "tiktok",
    "justone_youtube": "youtube",
    "justone_reddit": "reddit",
    "justone_twitter": "twitter",
    "justone_instagram": "instagram",
    "tikhub_social": "tikhub",
    "rnote_xhs": "rnote",
    "jzl_wechat": "jzl",
    "rss": "rss",
    "web_search": "web",
    "qiangua": "qiangua",
}

CONNECTOR_META: dict[str, dict[str, Any]] = {
    "web_search": {"scope": "公开网页检索与正文抽取 (DMXAPI，默认关闭)", "auth": "DMXAPI_KEY", "unit_cost_cny": 0.005},
    "rss": {"scope": "公开 RSS/Atom 源（零成本，需配合 --rss-feeds）", "auth": "none", "unit_cost_cny": 0.0},
    "justone_xhs": {"scope": "小红书 30 天声量、笔记详情与评论 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.15},
    "justone_douyin": {"scope": "抖音视频搜索、互动中位数与评论 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_wechat": {"scope": "微信公众号文章搜索 (JustOneAPI，¥0.80/次；省预算优先用 jzl)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.80},
    "justone_bilibili": {"scope": "B 站视频搜索与播放统计 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_commerce": {"scope": "京东/淘宝商品供给快照 (JustOneAPI，支持单选 jd 或 taobao)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.15},
    "justone_weibo": {"scope": "微博关键词检索与互动 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_zhihu": {"scope": "知乎问答与文章检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.20},
    "justone_tiktok": {"scope": "TikTok 关键词视频检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_youtube": {"scope": "YouTube 视频检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_reddit": {"scope": "Reddit 帖子与讨论检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_twitter": {"scope": "X / Twitter 推文检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "justone_instagram": {"scope": "Instagram 综合检索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN", "unit_cost_cny": 0.10},
    "tikhub_social": {"scope": "TikHub 社媒搜索 (小红书/抖音，需余额)", "auth": "TIKHUB_API_KEY", "unit_cost_cny": 0.07},
    "rnote_xhs": {"scope": "Rnote 小红书高稳定备源 (~¥0.07/次)", "auth": "RNOTE_API_KEY", "unit_cost_cny": 0.072},
    "jzl_wechat": {"scope": "大家啦/极致了微信检索 (~¥0.02/次，含阅读/点赞/在看)", "auth": "JZL_API_KEY", "unit_cost_cny": 0.02},
    "qiangua": {"scope": "已冻结（防千瓜账号风控封禁，不执行自动调用）", "auth": "local_qiangua", "unit_cost_cny": 0.0},
}


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "-", text.strip()).strip("-_")
    return (cleaned[:36] or "adhoc").lower()


def _parse_multi_values(items: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        for part in re.split(r"[,，\n]+", str(raw)):
            val = part.strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)
    return out


def resolve_connector_names(
    items: list[str] | None,
    *,
    include_web: bool = False,
) -> list[str]:
    """Normalize connector names and short aliases (e.g. xhs -> justone_xhs)."""
    raw_names = _parse_multi_values(items)
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_names:
        canonical = CONNECTOR_ALIASES.get(raw.lower(), raw)
        if canonical not in seen:
            seen.add(canonical)
            resolved.append(canonical)
    if not resolved:
        resolved = list(DEFAULT_ADHOC_CONNECTORS)
        seen.update(resolved)
    if include_web and "web_search" not in seen:
        resolved.append("web_search")
    return resolved


def list_connectors_status() -> list[dict[str, Any]]:
    """Inspect all registered connectors and report credential readiness without exposing secrets."""
    try:
        has_dmx = bool(_load_dmx_key())
    except Exception:
        has_dmx = False
    has_justone = bool(_load_justone_token())
    has_tikhub = bool(load_vendor_key("TIKHUB_API_KEY"))
    has_rnote = bool(load_vendor_key("RNOTE_API_KEY"))
    has_jzl = bool(load_vendor_key("JZL_API_KEY"))
    has_qiangua = False  # Frozen to protect Qiangua account from anti-bot suspension

    auth_ready = {
        "none": True,
        "DMXAPI_KEY": has_dmx,
        "JUSTONEAPI_TOKEN": has_justone,
        "TIKHUB_API_KEY": has_tikhub,
        "RNOTE_API_KEY": has_rnote,
        "JZL_API_KEY": has_jzl,
        "local_qiangua": has_qiangua,
    }

    rows: list[dict[str, Any]] = []
    for name in CONNECTOR_REGISTRY:
        meta = CONNECTOR_META.get(name, {"scope": "custom connector", "auth": "unknown"})
        auth = meta["auth"]
        ready = bool(auth_ready.get(auth, False))
        rows.append(
            {
                "alias": CONNECTOR_PRIMARY_ALIAS.get(name, name),
                "connector": name,
                "ready": ready,
                "auth": auth,
                "default_adhoc": name in DEFAULT_ADHOC_CONNECTORS,
                "unit_cost_cny": meta.get("unit_cost_cny"),
                "scope": meta["scope"],
            }
        )
    return rows


def _infer_commerce_platforms(raw_connectors: list[str] | None) -> list[str]:
    tokens = [t.lower() for t in _parse_multi_values(raw_connectors)]
    wants_all = any(t in ("commerce", "ecom", "justone_commerce") for t in tokens)
    wants_jd = "jd" in tokens
    wants_tb = "taobao" in tokens
    if wants_all or (wants_jd and wants_tb) or (not wants_jd and not wants_tb):
        return ["jd", "taobao"]
    return ["jd"] if wants_jd else ["taobao"]


def estimate_adhoc_cost(profile: dict[str, Any], *, synthesize: bool = False) -> dict[str, Any]:
    """Deterministic pre-flight cost estimate (zero network calls) for --dry-run and --max-budget."""
    breakdown: list[dict[str, Any]] = []
    total_calls = 0
    total_cny = 0.0
    for cname, cfg in (profile.get("connectors") or {}).items():
        if not cfg.get("enabled", True):
            continue
        est_calls = 0
        est_cny = 0.0
        detail_note = ""
        if cname == "web_search":
            qs = min(len(cfg.get("queries") or []), int(cfg.get("max_queries", 5)))
            ft = int(cfg.get("max_fetches", 2))
            est_calls = qs + ft
            est_cny = est_calls * 0.005
            detail_note = f"{qs} search + up to {ft} fetch (DMXAPI)"
        elif cname == "justone_xhs":
            kws = min(len(cfg.get("keywords") or []), int(cfg.get("max_search_calls", 2)))
            vol = 0 if (cfg.get("skip_volume") or int(cfg.get("page", 1)) > 1) else kws
            det = int(cfg.get("max_detail_calls", 0))
            cmt = int(cfg.get("max_comment_calls", 0))
            est_calls = vol + kws + det + cmt
            est_cny = vol * 0.20 + kws * 0.15 + det * 0.15 + cmt * 0.15
            detail_note = f"{vol} vol(¥0.20) + {kws} search(¥0.15) + {det} detail(¥0.15) + {cmt} comment(¥0.15)"
        elif cname == "justone_douyin":
            kws = min(len(cfg.get("keywords") or []), int(cfg.get("max_search_calls", 2)))
            cmt = int(cfg.get("max_comment_calls", 0))
            est_calls = kws + cmt
            est_cny = est_calls * 0.10
            detail_note = f"{kws} search + {cmt} comment (¥0.10/call)"
        elif cname == "justone_wechat":
            kws = min(len(cfg.get("keywords") or []), int(cfg.get("max_search_calls", 2)))
            est_calls = kws
            est_cny = kws * 0.80
            detail_note = f"{kws} search (¥0.80/call; tip: -p jzl is ~¥0.02/call)"
        elif cname == "justone_commerce":
            kws = min(len(cfg.get("keywords") or []), int(cfg.get("max_keywords", 2)))
            plats = list(cfg.get("platforms") or ["jd", "taobao"])
            est_calls = kws * len(plats)
            est_cny = est_calls * 0.15
            detail_note = f"{kws} keywords x {','.join(plats)} (¥0.15/call)"
        elif cname == "rss":
            est_calls = len(cfg.get("feeds") or [])
            est_cny = 0.0
            detail_note = f"{est_calls} RSS feeds (free)"
        elif cname == "qiangua":
            est_calls = 0
            est_cny = 0.0
            detail_note = "frozen (anti-bot risk guardrail)"
        else:
            kws = min(len(cfg.get("keywords") or []), int(cfg.get("max_search_calls", 2)))
            unit = float((CONNECTOR_META.get(cname) or {}).get("unit_cost_cny") or 0.10)
            est_calls = kws
            est_cny = kws * unit
            detail_note = f"{kws} search (~¥{unit:.3g}/call)"
        total_calls += est_calls
        total_cny += est_cny
        breakdown.append(
            {
                "connector": cname,
                "alias": CONNECTOR_PRIMARY_ALIAS.get(cname, cname),
                "est_max_calls": est_calls,
                "est_max_cost_cny": round(est_cny, 4),
                "detail": detail_note,
            }
        )
    if synthesize:
        breakdown.append(
            {
                "connector": "dmxapi_synthesize",
                "alias": "synthesize",
                "est_max_calls": 1,
                "est_max_cost_cny": 0.03,
                "detail": "1 LLM synthesis call (DMXAPI, est.)",
            }
        )
        total_calls += 1
        total_cny += 0.03
    return {
        "est_max_calls": total_calls,
        "est_max_cost_cny": round(total_cny, 4),
        "breakdown": breakdown,
    }


def build_adhoc_profile(
    topic: str,
    *,
    keywords: list[str] | None = None,
    web_queries: list[str] | None = None,
    connectors: list[str] | None = None,
    include_web: bool = False,
    rss_feeds: list[str] | None = None,
    tikhub_platform: str = "xiaohongshu",
    questions: list[str] | None = None,
    window_label: str = "近 30 天公开社媒与平台数据",
    max_calls: int = 2,
    sort: str = "general",
    days: int | None = None,
    page: int = 1,
    no_detail: bool = False,
    max_detail: int | None = None,
    max_comments: int | None = None,
    skip_volume: bool = False,
) -> dict[str, Any]:
    """Construct an ephemeral in-memory profile dict for one-off collection/synthesis."""
    topic_clean = topic.strip()
    if not topic_clean:
        raise ValueError("topic must not be empty")

    kw_list = _parse_multi_values(keywords) or [topic_clean]
    q_list = _parse_multi_values(web_queries) or list(kw_list)
    conn_list = resolve_connector_names(connectors, include_web=include_web)
    commerce_platforms = _infer_commerce_platforms(connectors)
    feed_list = _parse_multi_values(rss_feeds)
    question_list = [str(q).strip() for q in (questions or []) if str(q).strip()]
    cap = max(1, int(max_calls))
    pg = max(1, int(page))
    eff_detail = 0 if no_detail else (max(0, int(max_detail)) if max_detail is not None else min(3, cap + 1))
    eff_comments = 0 if no_detail else (max(0, int(max_comments)) if max_comments is not None else min(2, cap))

    connectors_cfg: dict[str, dict[str, Any]] = {}
    for cname in conn_list:
        if cname == "web_search":
            connectors_cfg[cname] = {
                "enabled": True,
                "queries": q_list,
                "max_queries": max(cap, len(q_list)),
                "max_fetches": 0 if no_detail else min(2, cap),
            }
        elif cname == "justone_xhs":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
                "max_detail_calls": eff_detail,
                "max_comment_calls": eff_comments,
                "sort": sort,
                "days": days,
                "page": pg,
                "skip_volume": skip_volume,
            }
        elif cname == "justone_douyin":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
                "max_comment_calls": eff_comments,
                "sort": sort,
                "days": days,
                "page": pg,
            }
        elif cname == "justone_commerce":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_keywords": cap,
                "platforms": commerce_platforms,
                "page": pg,
            }
        elif cname == "tikhub_social":
            connectors_cfg[cname] = {
                "enabled": True,
                "platform": tikhub_platform.strip().lower() or "xiaohongshu",
                "keywords": kw_list,
                "max_search_calls": cap,
                "page": pg,
            }
        elif cname == "rss":
            connectors_cfg[cname] = {
                "enabled": True,
                "feeds": feed_list,
                "max_items_per_feed": 4,
            }
        elif cname == "qiangua":
            connectors_cfg[cname] = {"enabled": False}
        else:
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
                "sort": sort,
                "days": days,
                "page": pg,
            }

    return {
        "project_id": f"adhoc-{_slugify(topic_clean)}",
        "display_name": topic_clean,
        "profile_rev": f"{dt.datetime.now(TZ).strftime('%Y%m%d')}-01",
        "semantic": {
            "brand": topic_clean,
            "market": "",
            "stage": "单次专题分析",
            "competitors": [],
            "core_questions": question_list or [f"围绕「{topic_clean}」梳理最新公开动态、平台反馈与值得关注的变化"],
            "boundaries": ["仅依据本轮已核验的公开来源与平台数据，不编造未核实结论"],
        },
        "procedural": {
            "max_findings": 4,
            "tone": "直接、客观、结论先行、保留原始证据出处",
            "guidelines": [],
        },
        "connectors": connectors_cfg,
        "delivery": {
            "window_label": window_label,
            "publish_readonly_web": False,
        },
    }


def render_evidence_markdown(
    *,
    topic: str,
    keywords: list[str],
    window_label: str,
    generated_at: str,
    text_facts: list[TextFact],
    metric_facts: list[MetricFact],
) -> str:
    """Render clean, reader/agent-ready Markdown evidence pack (zero ops/cost leakage)."""
    lines: list[str] = [
        f"# 单次证据包：{topic}",
        "",
        f"- 生成时间：{generated_at}",
        f"- 观察窗口：{window_label}",
        f"- 检索词：{'、'.join(keywords)}",
        f"- 证据总量：{len(text_facts)} 条文本证据，{len(metric_facts)} 组结构化指标",
        "",
    ]

    if metric_facts:
        lines.append("## 一、结构化指标")
        lines.append("")
        for m in metric_facts:
            lines.append(f"### [{m.metric_id}] {m.title}")
            if m.window:
                lines.append(f"- 时间/来源窗口：{m.window}")
            if m.methodology:
                lines.append(f"- 口径说明：{m.methodology}")
            lines.append("")
            if m.columns and m.rows:
                header = "| " + " | ".join(str(c) for c in m.columns) + " |"
                sep = "| " + " | ".join("---" for _ in m.columns) + " |"
                lines.append(header)
                lines.append(sep)
                for row in m.rows:
                    vals = [str(row.get(c, "—")).replace("|", "\\|").replace("\n", " ") for c in m.columns]
                    lines.append("| " + " | ".join(vals) + " |")
                lines.append("")

    lines.append("## 二、多平台文本证据")
    lines.append("")
    if not text_facts:
        lines.append("本轮未采集到有效文本证据。")
        lines.append("")
        return "\n".join(lines)

    by_conn: dict[str, list[TextFact]] = {}
    for f in text_facts:
        by_conn.setdefault(f.connector, []).append(f)

    for cname, items in by_conn.items():
        lines.append(f"### 来源组：`{cname}`（{len(items)} 条）")
        lines.append("")
        for f in items:
            date_part = f" · {f.published_at}" if f.published_at else ""
            lines.append(f"#### [{f.fact_id}] {f.title or '(无标题)'}")
            meta_bits = [f"来源：{f.source_name}{date_part}", f"层级：`{f.content_level}`"]
            if f.query:
                meta_bits.append(f"命中词：`{f.query}`")
            if f.url:
                meta_bits.append(f"[原链接]({f.url})")
            lines.append("- " + " | ".join(meta_bits))
            if f.metrics:
                metric_str = " / ".join(f"{k}={v}" for k, v in f.metrics.items() if v not in (None, ""))
                if metric_str:
                    lines.append(f"- 互动/指标：{metric_str}")
            body = (f.content or "").strip()
            if body:
                lines.append("")
                lines.append(body)
            if f.comments:
                lines.append("")
                lines.append("精选评论：")
                for c in f.comments[:6]:
                    author = str(c.get("author") or "用户").strip()
                    ctext = str(c.get("content") or "").strip().replace("\n", " ")
                    likes = c.get("likes")
                    like_tag = f"（赞 {likes}）" if likes not in (None, "") else ""
                    if ctext:
                        lines.append(f"- **{author}**{like_tag}：{ctext}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_adhoc(
    topic: str,
    *,
    keywords: list[str] | None = None,
    web_queries: list[str] | None = None,
    connectors: list[str] | None = None,
    include_web: bool = False,
    rss_feeds: list[str] | None = None,
    tikhub_platform: str = "xiaohongshu",
    questions: list[str] | None = None,
    window_label: str = "近 30 天公开社媒与平台数据",
    max_calls: int = 2,
    sort: str = "general",
    days: int | None = None,
    page: int = 1,
    no_detail: bool = False,
    max_detail: int | None = None,
    max_comments: int | None = None,
    skip_volume: bool = False,
    exclude_urls: set[str] | list[str] | None = None,
    synthesize: bool = False,
    dry_run: bool = False,
    max_budget: float | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a single standalone multi-platform collection (and optional LLM brief synthesis)."""
    profile = build_adhoc_profile(
        topic,
        keywords=keywords,
        web_queries=web_queries,
        connectors=connectors,
        include_web=include_web,
        rss_feeds=rss_feeds,
        tikhub_platform=tikhub_platform,
        questions=questions,
        window_label=window_label,
        max_calls=max_calls,
        sort=sort,
        days=days,
        page=page,
        no_detail=no_detail,
        max_detail=max_detail,
        max_comments=max_comments,
        skip_volume=skip_volume,
    )
    kw_list = _parse_multi_values(keywords) or [topic.strip()]
    estimate = estimate_adhoc_cost(profile, synthesize=synthesize)
    if dry_run:
        return {
            "dry_run": True,
            "topic": topic.strip(),
            "keywords": kw_list,
            "connectors_requested": list((profile.get("connectors") or {}).keys()),
            "synthesize": synthesize,
            **estimate,
        }
    if max_budget is not None and estimate["est_max_cost_cny"] > float(max_budget):
        raise ValueError(
            f"预估上限费用 ¥{estimate['est_max_cost_cny']:.2f} 超过 --max-budget ¥{float(max_budget):.2f}，"
            f"已中止调用（可用 --dry-run 查看明细或加 --no-detail / 减少平台与关键词）"
        )
    generated_at = now_cst_iso()
    stamp = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{_slugify(topic)}-{secrets.token_hex(2)}"

    target_dir = Path(out_dir).expanduser() if out_dir else (Path.cwd() / "adhoc-runs" / run_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    exclude_set = {str(u).strip() for u in (exclude_urls or []) if str(u).strip()} or None
    text_facts, metric_facts, conn_statuses = collect_all(profile, exclude_urls=exclude_set)

    facts_payload = {
        "run_id": run_id,
        "topic": topic.strip(),
        "keywords": kw_list,
        "window_label": window_label,
        "generated_at": generated_at,
        "connectors_requested": list((profile.get("connectors") or {}).keys()),
        "text_facts": [f.to_dict() for f in text_facts],
        "metric_facts": [m.to_dict() for m in metric_facts],
    }
    facts_path = target_dir / "facts.json"
    facts_path.write_text(json.dumps(facts_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    evidence_md = render_evidence_markdown(
        topic=topic.strip(),
        keywords=kw_list,
        window_label=window_label,
        generated_at=generated_at,
        text_facts=text_facts,
        metric_facts=metric_facts,
    )
    evidence_md_path = target_dir / "evidence.md"
    evidence_md_path.write_text(evidence_md, encoding="utf-8")

    artifacts: dict[str, str] = {
        "facts_json": str(facts_path),
        "evidence_md": str(evidence_md_path),
    }
    llm_meta: dict[str, Any] = {}
    findings_headlines: list[str] = []

    if synthesize:
        brief = synthesize_brief(
            profile,
            [],
            text_facts,
            metric_facts,
            conn_statuses,
            issue_id=run_id,
            round_label="ADHOC",
            window_label=window_label,
        )
        llm_meta = brief.llm_meta
        findings_headlines = [f.headline for f in brief.findings]
        brief_json_path = target_dir / "brief.json"
        brief_md_path = target_dir / "brief.md"
        evidence_html_path = target_dir / "evidence.html"
        brief_json_path.write_text(json.dumps(brief.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        brief_md_path.write_text(render_email_text(brief), encoding="utf-8")
        evidence_html_path.write_text(render_evidence_html(brief), encoding="utf-8")
        artifacts["brief_json"] = str(brief_json_path)
        artifacts["brief_md"] = str(brief_md_path)
        artifacts["evidence_html"] = str(evidence_html_path)

    run_log = {
        "run_id": run_id,
        "topic": topic.strip(),
        "generated_at": generated_at,
        "synthesize": synthesize,
        "connector_statuses": [c.to_dict() for c in conn_statuses],
        "est_total_cost_rmb": round(sum(c.est_cost_rmb for c in conn_statuses), 4),
        "llm_meta": llm_meta,
    }
    run_log_path = target_dir / "run_log.json"
    run_log_path.write_text(json.dumps(run_log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    artifacts["run_log_json"] = str(run_log_path)

    return {
        "run_id": run_id,
        "topic": topic.strip(),
        "keywords": kw_list,
        "out_dir": str(target_dir),
        "facts_collected": len(text_facts),
        "metrics_collected": len(metric_facts),
        "synthesized": synthesize,
        "finding_headlines": findings_headlines,
        "connector_statuses": [c.to_dict() for c in conn_statuses],
        "artifacts": artifacts,
    }


def social_fetch_main(argv: list[str] | None = None) -> int:
    """Delegate to the full `social-fetch` toolbox CLI in `social_fetch.py`."""
    from .social_fetch import main as _toolbox_main

    return _toolbox_main(argv)
