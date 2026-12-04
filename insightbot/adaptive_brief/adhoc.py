"""Lightweight ad-hoc (one-off) multi-platform data collection & optional synthesis."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import re
import secrets
import sys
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
    "tikhub_social": "tikhub",
    "rnote_xhs": "rnote",
    "jzl_wechat": "jzl",
    "rss": "rss",
    "web_search": "web",
    "qiangua": "qiangua",
}

CONNECTOR_META: dict[str, dict[str, str]] = {
    "web_search": {"scope": "公开网页检索与正文抽取 (DMXAPI)", "auth": "DMXAPI_KEY"},
    "rss": {"scope": "公开 RSS/Atom 源（需配合 --rss-feeds）", "auth": "none"},
    "justone_xhs": {"scope": "小红书 30 天声量、笔记详情与评论 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN"},
    "justone_douyin": {"scope": "抖音视频搜索、互动中位数与评论 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN"},
    "justone_wechat": {"scope": "微信公众号文章搜索 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN"},
    "justone_bilibili": {"scope": "B 站视频搜索与播放统计 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN"},
    "justone_commerce": {"scope": "京东与淘宝商品供给快照 (JustOneAPI)", "auth": "JUSTONEAPI_TOKEN"},
    "tikhub_social": {"scope": "TikHub 社媒搜索 (小红书/抖音)", "auth": "TIKHUB_API_KEY"},
    "rnote_xhs": {"scope": "Rnote 小红书备源", "auth": "RNOTE_API_KEY"},
    "jzl_wechat": {"scope": "大家啦/极致了微信补充源", "auth": "JZL_API_KEY"},
    "qiangua": {"scope": "千瓜本地席位检测（仅限已登录主机）", "auth": "local_qiangua"},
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
    has_qiangua = (Path.home() / "AutomationHub/qiangua-insights/scripts/qiangua_cli.py").is_file()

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
                "scope": meta["scope"],
            }
        )
    return rows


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
) -> dict[str, Any]:
    """Construct an ephemeral in-memory profile dict for one-off collection/synthesis."""
    topic_clean = topic.strip()
    if not topic_clean:
        raise ValueError("topic must not be empty")

    kw_list = _parse_multi_values(keywords) or [topic_clean]
    q_list = _parse_multi_values(web_queries) or list(kw_list)
    conn_list = resolve_connector_names(connectors, include_web=include_web)
    feed_list = _parse_multi_values(rss_feeds)
    question_list = [str(q).strip() for q in (questions or []) if str(q).strip()]
    cap = max(1, int(max_calls))

    connectors_cfg: dict[str, dict[str, Any]] = {}
    for cname in conn_list:
        if cname == "web_search":
            connectors_cfg[cname] = {
                "enabled": True,
                "queries": q_list,
                "max_queries": max(cap, len(q_list)),
                "max_fetches": min(2, cap),
            }
        elif cname == "justone_xhs":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
                "max_detail_calls": min(3, cap + 1),
                "max_comment_calls": min(2, cap),
            }
        elif cname == "justone_douyin":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
                "max_comment_calls": min(2, cap),
            }
        elif cname == "justone_commerce":
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_keywords": cap,
                "platforms": ["jd", "taobao"],
            }
        elif cname == "tikhub_social":
            connectors_cfg[cname] = {
                "enabled": True,
                "platform": tikhub_platform.strip().lower() or "xiaohongshu",
                "keywords": kw_list,
                "max_search_calls": cap,
            }
        elif cname == "rss":
            connectors_cfg[cname] = {
                "enabled": True,
                "feeds": feed_list,
                "max_items_per_feed": 4,
            }
        elif cname == "qiangua":
            connectors_cfg[cname] = {"enabled": True}
        else:
            connectors_cfg[cname] = {
                "enabled": True,
                "keywords": kw_list,
                "max_search_calls": cap,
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
    synthesize: bool = False,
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
    )
    kw_list = _parse_multi_values(keywords) or [topic.strip()]
    generated_at = now_cst_iso()
    stamp = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{_slugify(topic)}-{secrets.token_hex(2)}"

    target_dir = Path(out_dir).expanduser() if out_dir else (Path.cwd() / "adhoc-runs" / run_id)
    target_dir.mkdir(parents=True, exist_ok=True)

    text_facts, metric_facts, conn_statuses = collect_all(profile)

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
    """Standalone CLI entrypoint for `social-fetch` (data connectors only by default; zero DMXAPI)."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in ("status", "connectors"):
        print(json.dumps({"connectors": list_connectors_status()}, ensure_ascii=False, indent=2))
        return 0

    parser = argparse.ArgumentParser(
        prog="social-fetch",
        description=(
            "单次多平台社媒/电商取数工具（默认仅调纯数据接口：xhs,douyin,wechat，不消耗 DMXAPI）。\n"
            "输出 facts.json、evidence.md 与 run_log.json。"
        ),
        epilog=(
            "示例：\n"
            "  social-fetch status\n"
            "  social-fetch \"品牌名\" -k \"关键词1,关键词2\"\n"
            "  social-fetch \"品牌名\" -k \"关键词1\" -p xhs,douyin,commerce,jzl -n 2 -o ./tmp-evidence\n"
            "可用短名：xhs, douyin, wechat, bili, commerce, tikhub, rnote, jzl, rss, web"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("topic", nargs="?", default=None, help="分析主题或品牌名称（或传 status 查看接口状态）")
    parser.add_argument("--topic", dest="topic_opt", default=None, help="可选：显式指定主题名称")
    parser.add_argument("--status", action="store_true", help="查看各连接器凭据就绪状态（零 API 调用）")
    parser.add_argument(
        "-k",
        "--keywords",
        action="append",
        default=[],
        help="检索关键词（可重复或逗号分隔；默认使用主题名）",
    )
    parser.add_argument(
        "-p",
        "--platforms",
        "--connectors",
        dest="connectors",
        action="append",
        default=[],
        help="平台列表，支持短名或连接器全名（默认: xhs,douyin,wechat）",
    )
    parser.add_argument("-n", "--max-calls", type=int, default=2, help="单平台最大搜索次数（默认: 2）")
    parser.add_argument("-o", "--out-dir", default=None, help="输出目录（默认: ./adhoc-runs/<timestamp>-<slug>）")
    parser.add_argument("--tikhub-platform", default="xiaohongshu", help="TikHub 平台：xiaohongshu 或 douyin")
    parser.add_argument("--rss-feeds", action="append", default=[], help="RSS/Atom 源 URL（配合 -p rss）")
    parser.add_argument("--window", default="近 30 天公开社媒与平台数据", help="观察窗口标注")
    parser.add_argument("--with-web", action="store_true", help="显式追加 DMXAPI web_search（默认关闭）")
    parser.add_argument("--queries", action="append", default=[], help="web_search 查询词（配合 --with-web 或 -p web）")
    parser.add_argument(
        "--synthesize",
        action="store_true",
        help="显式开启 DMXAPI LLM 综合并生成 brief.md / evidence.html（默认关闭）",
    )
    parser.add_argument("--question", action="append", default=[], help="可选分析问题（配合 --synthesize）")

    args = parser.parse_args(raw_argv)
    if args.status:
        print(json.dumps({"connectors": list_connectors_status()}, ensure_ascii=False, indent=2))
        return 0

    topic = (args.topic_opt or args.topic or "").strip()
    if not topic:
        parser.error("请提供分析主题，或运行 `social-fetch status` 查看连接器状态")

    res = run_adhoc(
        topic,
        keywords=args.keywords or None,
        web_queries=args.queries or None,
        connectors=args.connectors or None,
        include_web=args.with_web,
        rss_feeds=args.rss_feeds or None,
        tikhub_platform=args.tikhub_platform,
        questions=args.question or None,
        window_label=args.window,
        max_calls=args.max_calls,
        synthesize=args.synthesize,
        out_dir=Path(args.out_dir) if args.out_dir else None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0
