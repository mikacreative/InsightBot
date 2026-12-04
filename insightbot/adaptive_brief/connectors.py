"""Pluggable data connectors emitting the unified Fact Protocol (TextFact + MetricFact)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import statistics
import subprocess
import time
from typing import Any
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from .connectors_ext import EXTENDED_CONNECTORS, load_vendor_key
from .models import ConnectorStatus, MetricFact, TextFact

TZ = ZoneInfo("Asia/Shanghai")
JUSTONE_BASE = "https://api.justoneapi.com"
JUSTONE_SEARCH_V2_COST = 0.15
JUSTONE_SEARCH_V1_COST = 0.20
JUSTONE_DETAIL_V1_COST = 0.15
JUSTONE_COMMENT_V2_COST = 0.15
DMX_SEARCH_COST = 0.005


def _load_dmx_key() -> str:
    key = os.environ.get("DMXAPI_KEY", "").strip()
    if key:
        return key
    for path in (
        Path.home() / ".config/automationhub/dmxapi.env",
        Path.home() / ".config/automationhub/vendors.env",
        Path.home() / "Library/Application Support/RecordingAutoProcessor/runtime/secrets.env",
    ):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "DMXAPI_KEY" and v.strip():
                return v.strip().strip('"').strip("'")
    raise RuntimeError("DMXAPI_KEY not configured")


def _dmx_post(url: str, body: dict[str, Any], api_key: str, timeout: int = 45) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "InsightBot-AdaptiveBrief/0.1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_justone_token() -> str:
    env_tok = load_vendor_key("JUSTONEAPI_TOKEN")
    if env_tok:
        return env_tok
    mcp_path = Path.home() / ".workbuddy/mcp.json"
    if mcp_path.is_file():
        cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
        auth = (((cfg.get("mcpServers") or {}).get("justoneapi") or {}).get("headers") or {}).get("Authorization", "")
        if " " in auth:
            return auth.split(" ", 1)[1].strip()
    return ""


def _justone_get(path: str, params: dict[str, Any], token: str, timeout: int = 25, retry: int = 1) -> tuple[int, Any, str]:
    q = dict(params)
    q["token"] = token
    url = f"{JUSTONE_BASE}{path}?{urllib.parse.urlencode(q)}"
    last_code, last_data, last_msg = -1, None, ""
    for attempt in range(retry + 1):
        req = urllib.request.Request(url, headers={"User-Agent": "InsightBot-AdaptiveBrief/0.1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        last_code = int(data.get("code", -1))
        last_data = data.get("data")
        last_msg = str(data.get("message") or "")
        if last_code == 0 or last_code not in (301, 302, 303) or attempt == retry:
            return last_code, last_data, last_msg
        time.sleep(1.5)
    return last_code, last_data, last_msg


def _fmt_epoch_date(ts: Any) -> str:
    if not ts:
        return ""
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        return dt.datetime.fromtimestamp(val, tz=TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


class WebSearchConnector:
    """Live public web search + on-demand full-article fetch via DMXAPI deepseek-search/fetch."""

    name = "web_search"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", True):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")

        queries = [str(q).strip() for q in (cfg.get("queries") or []) if str(q).strip()]
        max_queries = int(cfg.get("max_queries", 5))
        max_fetches = int(cfg.get("max_fetches", 2))
        queries = queries[:max_queries]
        if not queries:
            return [], [], ConnectorStatus(self.name, "skipped", note="no queries configured")

        try:
            api_key = _load_dmx_key()
        except Exception as exc:
            return [], [], ConnectorStatus(self.name, "failed", note=str(exc))

        facts: list[TextFact] = []
        seen_urls: set[str] = set(exclude_urls or set())
        api_calls = 0
        fetches_done = 0
        errors: list[str] = []
        idx = start_fact_idx

        for q in queries:
            try:
                data = _dmx_post(
                    "https://www.dmxapi.cn/v1/tools/search",
                    {"model": "deepseek-search", "query": q},
                    api_key,
                    timeout=40,
                )
                api_calls += 1
            except Exception as exc:
                errors.append(f"search({q[:18]}): {type(exc).__name__}")
                continue

            results = (data.get("results") or [])[:5]
            for item in results:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                title = str(item.get("title") or "").strip()
                if not url or not url.startswith(("http://", "https://")) or url in seen_urls:
                    continue
                seen_urls.add(url)
                summary = str(item.get("summary") or item.get("snippet") or "").strip()
                pub_date = str(item.get("date") or "").strip()[:10]
                site = str(item.get("site_name") or urllib.parse.urlsplit(url).netloc).strip()
                content = summary[:800]
                level = "search_snippet"

                # On-demand deep fetch for top dated articles with substantive titles
                if fetches_done < max_fetches and pub_date >= "2026-06-01" and len(summary) < 350:
                    try:
                        fdata = _dmx_post(
                            "https://www.dmxapi.cn/v1/tools/fetch",
                            {"model": "deepseek-fetch", "url": url},
                            api_key,
                            timeout=35,
                        )
                        api_calls += 1
                        fetched_txt = str(fdata.get("content") or "").strip()
                        if len(fetched_txt) > len(content):
                            content = fetched_txt[:2200]
                            level = "web_article"
                            fetches_done += 1
                    except Exception:
                        pass

                facts.append(
                    TextFact(
                        fact_id=f"F{idx:03d}",
                        connector=self.name,
                        source_name=site[:60],
                        title=title[:180],
                        content=content,
                        content_level=level,
                        url=url,
                        published_at=pub_date,
                        query=q,
                    )
                )
                idx += 1

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        note = f"{len(queries)} queries, {fetches_done} full-page fetches"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return (
            facts,
            [],
            ConnectorStatus(
                connector=self.name,
                status=status,
                facts_count=len(facts),
                metrics_count=0,
                api_calls=api_calls,
                est_cost_rmb=round(api_calls * DMX_SEARCH_COST, 4),
                note=note,
            ),
        )


class JustOneXhsConnector:
    """Xiaohongshu connector via JustOneAPI REST: search -> deterministic stats -> N+1 full body & comments."""

    name = "justone_xhs"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", True):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")

        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        max_search = int(cfg.get("max_search_calls", 3))
        max_detail = max(0, int(cfg.get("max_detail_calls", 3)))
        max_comment = max(0, int(cfg.get("max_comment_calls", 2)))
        page = max(1, int(cfg.get("page", 1)))
        skip_volume = bool(cfg.get("skip_volume", False))
        sort_raw = str(cfg.get("sort", "general")).strip().lower()
        sort_map = {
            "general": "general",
            "latest": "time_descending",
            "time": "time_descending",
            "time_descending": "time_descending",
            "popular": "popularity_descending",
            "hot": "popularity_descending",
            "popularity_descending": "popularity_descending",
        }
        xhs_sort = sort_map.get(sort_raw, "general")
        days = cfg.get("days")
        note_time = "_0"
        if days is not None:
            try:
                d_int = int(days)
                if d_int <= 1:
                    note_time = "_1"
                elif d_int <= 7:
                    note_time = "_7"
                elif d_int <= 180:
                    note_time = "_180"
            except Exception:
                pass
        keywords = keywords[:max_search]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        seen_ids: set[str] = set()
        exclude = set(exclude_urls or set())
        all_candidates: list[dict[str, Any]] = []
        keyword_rows: list[dict[str, Any]] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []

        # Step 1: Candidate discovery via search-note/v2 + optional 30d volume via search/v1
        end_dt = dt.datetime.now(TZ)
        start_dt = end_dt - dt.timedelta(days=30)
        start_str = start_dt.strftime("%Y-%m-%d 00:00:00")
        end_str = end_dt.strftime("%Y-%m-%d 23:59:59")

        for kw in keywords:
            vol_30d: Any = "—"
            if not skip_volume and page == 1:
                try:
                    vcode, vdata, _ = _justone_get(
                        "/api/search/v1",
                        {"keyword": kw, "source": "XIAOHONGSHU", "start": start_str, "end": end_str},
                        token,
                        retry=1,
                    )
                    api_calls += 1
                    if vcode == 0 and isinstance(vdata, dict) and vdata.get("totalNumber") is not None:
                        est_cost += JUSTONE_SEARCH_V1_COST
                        vol_30d = int(vdata.get("totalNumber") or 0)
                except Exception:
                    pass

            try:
                code, data, msg = _justone_get(
                    "/api/xiaohongshu/search-note/v2",
                    {
                        "keyword": kw,
                        "page": page,
                        "sort": xhs_sort,
                        "noteType": "_0",
                        "noteTime": note_time,
                    },
                    token,
                    retry=1,
                )
                api_calls += 1
                if code != 0 or not isinstance(data, dict):
                    errors.append(f"search({kw}): code={code} {msg[:60]}")
                    continue
                est_cost += JUSTONE_SEARCH_V2_COST
                raw_items = data.get("items") or data.get("notes") or []
                notes = [
                    (it.get("note") if isinstance(it, dict) and isinstance(it.get("note"), dict) else it)
                    for it in raw_items
                    if isinstance(it, dict)
                ]
                notes = [n for n in notes if isinstance(n, dict) and (n.get("id") or n.get("note_id"))]
                engagements: list[int] = []
                comment_counts: list[int] = []
                for n in notes:
                    nid = str(n.get("id") or n.get("note_id") or "").strip()
                    if not nid:
                        continue
                    url = f"https://www.xiaohongshu.com/explore/{nid}"
                    likes = int(n.get("liked_count") or 0)
                    collects = int(n.get("collected_count") or 0)
                    comments = int(n.get("comments_count") or 0)
                    shares = int(n.get("shared_count") or 0)
                    eng = likes + collects + comments + shares
                    engagements.append(eng)
                    comment_counts.append(comments)
                    if nid in seen_ids or url in exclude:
                        continue
                    seen_ids.add(nid)
                    user = n.get("user") or {}
                    all_candidates.append(
                        {
                            "note_id": nid,
                            "url": url,
                            "keyword": kw,
                            "title": str(n.get("title") or "").strip() or str(n.get("desc") or "")[:40].strip(),
                            "snippet": str(n.get("desc") or "").strip(),
                            "author": str(user.get("nickname") or n.get("nickname") or "").strip(),
                            "published_at": _fmt_epoch_date(n.get("timestamp") or n.get("time")),
                            "likes": likes,
                            "collects": collects,
                            "comments": comments,
                            "shares": shares,
                            "engagement": eng,
                        }
                    )
                med_eng = round(statistics.median(engagements), 1) if engagements else 0
                med_cmt = round(statistics.median(comment_counts), 1) if comment_counts else 0
                max_eng = max(engagements) if engagements else 0
                keyword_rows.append(
                    {
                        "关键词": kw,
                        "近30天声量(search/v1)": vol_30d,
                        "首屏样本数": len(notes),
                        "互动中位数(赞藏评分)": med_eng,
                        "评论中位数": med_cmt,
                        "最高互动": max_eng,
                    }
                )
            except Exception as exc:
                errors.append(f"search({kw}): {type(exc).__name__}: {str(exc)[:60]}")

        metrics: list[MetricFact] = []
        if keyword_rows:
            metrics.append(
                MetricFact(
                    metric_id="M001",
                    connector=self.name,
                    title="小红书关键词声量与互动分布（Deterministic Stats）",
                    window=f"近 30 天 ({start_dt.strftime('%Y-%m-%d')}~{end_dt.strftime('%Y-%m-%d')}) · JustOneAPI",
                    methodology="近30天声量取自 search/v1；互动中位数取自 search-note/v2 general 排序首屏样本（抗头部爆款失真）；声量与互动采样口径不同，不交叉相除。",
                    columns=["关键词", "近30天声量(search/v1)", "首屏样本数", "互动中位数(赞藏评分)", "评论中位数", "最高互动"],
                    rows=keyword_rows,
                )
            )

        # Step 2: Select top candidates (prioritize notes with comments & substantive engagement, balanced across keywords)
        all_candidates.sort(key=lambda c: (c["comments"] * 3 + c["engagement"]), reverse=True)
        selected: list[dict[str, Any]] = []
        used_kw: dict[str, int] = {}
        for cand in all_candidates:
            if len(selected) >= max_detail:
                break
            kw = cand["keyword"]
            if used_kw.get(kw, 0) >= max(1, (max_detail + len(keywords) - 1) // max(1, len(keywords))):
                continue
            selected.append(cand)
            used_kw[kw] = used_kw.get(kw, 0) + 1
        # Fill remaining detail slots if any
        for cand in all_candidates:
            if len(selected) >= max_detail:
                break
            if cand not in selected:
                selected.append(cand)

        # Step 3: On-demand N+1 full body (`get-note-detail/v1`) and top comments (`get-note-comment/v2`)
        facts: list[TextFact] = []
        idx = start_fact_idx
        comments_fetched = 0

        for cand in selected:
            nid = cand["note_id"]
            full_body = cand["snippet"]
            level = "search_snippet"
            pub_date = cand["published_at"]

            try:
                code, data, msg = _justone_get("/api/xiaohongshu/get-note-detail/v1", {"noteId": nid}, token)
                api_calls += 1
                if code == 0 and isinstance(data, list) and data:
                    est_cost += JUSTONE_DETAIL_V1_COST
                    note_list = (data[0] or {}).get("note_list") or []
                    if note_list and isinstance(note_list[0], dict):
                        nd = note_list[0]
                        desc = str(nd.get("desc") or "").strip()
                        if desc:
                            full_body = desc[:2000]
                            level = "full_body"
                        if not pub_date:
                            pub_date = _fmt_epoch_date(nd.get("time"))
                        if not cand["title"] and nd.get("title"):
                            cand["title"] = str(nd.get("title")).strip()
                elif code != 0:
                    errors.append(f"detail({nid[:8]}): code={code}")
            except Exception as exc:
                errors.append(f"detail({nid[:8]}): {type(exc).__name__}")

            top_comments: list[dict[str, Any]] = []
            if comments_fetched < max_comment and cand["comments"] > 0:
                try:
                    code, cdata, msg = _justone_get("/api/xiaohongshu/get-note-comment/v2", {"noteId": nid}, token)
                    api_calls += 1
                    if code == 0 and isinstance(cdata, dict):
                        est_cost += JUSTONE_COMMENT_V2_COST
                        comments_fetched += 1
                        for c in (cdata.get("comments") or [])[:8]:
                            if not isinstance(c, dict):
                                continue
                            ctext = str(c.get("content") or "").strip()
                            if not ctext:
                                continue
                            u = c.get("user") or {}
                            sub_texts = [
                                str(sc.get("content") or "").strip()
                                for sc in (c.get("sub_comments") or [])[:2]
                                if isinstance(sc, dict) and str(sc.get("content") or "").strip()
                            ]
                            top_comments.append(
                                {
                                    "author": str(u.get("nickname") or "匿名用户")[:30],
                                    "content": ctext[:300],
                                    "likes": int(c.get("like_count") or 0),
                                    "sub_replies": sub_texts,
                                }
                            )
                except Exception as exc:
                    errors.append(f"comment({nid[:8]}): {type(exc).__name__}")

            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"小红书 · {cand['author'] or '用户'}",
                    title=cand["title"][:160],
                    content=full_body,
                    content_level=level,
                    url=cand["url"],
                    published_at=pub_date,
                    query=cand["keyword"],
                    metrics={
                        "likes": cand["likes"],
                        "collects": cand["collects"],
                        "comments": cand["comments"],
                        "shares": cand["shares"],
                        "engagement": cand["engagement"],
                    },
                    comments=top_comments,
                )
            )
            idx += 1

        # Include a few extra high-signal candidate titles strictly marked as search_snippet for reference table only
        for cand in all_candidates:
            if len(facts) >= max_detail + 3:
                break
            if cand in selected:
                continue
            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"小红书 · {cand['author'] or '用户'}",
                    title=cand["title"][:160],
                    content=cand["snippet"][:180],
                    content_level="search_snippet",
                    url=cand["url"],
                    published_at=cand["published_at"],
                    query=cand["keyword"],
                    metrics={
                        "likes": cand["likes"],
                        "collects": cand["collects"],
                        "comments": cand["comments"],
                        "engagement": cand["engagement"],
                    },
                )
            )
            idx += 1

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        body_cnt = sum(1 for f in facts if f.content_level == "full_body")
        note = f"{len(keywords)} keywords, {body_cnt} full bodies, {comments_fetched} comment threads"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return (
            facts,
            metrics,
            ConnectorStatus(
                connector=self.name,
                status=status,
                facts_count=len(facts),
                metrics_count=len(metrics),
                api_calls=api_calls,
                est_cost_rmb=round(est_cost, 4),
                note=note,
            ),
        )


class QianguaConnector:
    """Optional Qiangua structure/trend connector with transparent cookie-expiry degradation."""

    name = "qiangua"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        cli = Path.home() / "AutomationHub/qiangua-insights/scripts/qiangua_cli.py"
        py = Path.home() / "AutomationHub/.venv/bin/python"
        if not cli.is_file() or not py.is_file():
            return [], [], ConnectorStatus(self.name, "skipped", note="local qiangua-insights CLI unavailable")
        try:
            res = subprocess.run(
                [str(py), str(cli), "auth", "health-check"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = (res.stdout or "") + "\n" + (res.stderr or "")
            if '"status": "expired"' in out or "401" in out or "请登录" in out:
                return (
                    [],
                    [],
                    ConnectorStatus(
                        connector=self.name,
                        status="skipped",
                        note="千瓜 Cookie 已过期（401），本轮自动跳过结构层指标，不阻塞主链路；如需 SOV/达人金字塔请扫码续签",
                    ),
                )
        except Exception as exc:
            return [], [], ConnectorStatus(self.name, "skipped", note=f"health-check error: {type(exc).__name__}")
        return [], [], ConnectorStatus(self.name, "skipped", note="ready (no structure queries configured)")


CONNECTOR_REGISTRY = {
    "web_search": WebSearchConnector(),
    "justone_xhs": JustOneXhsConnector(),
    "qiangua": QianguaConnector(),
    **EXTENDED_CONNECTORS,
}


def collect_all(
    profile: dict[str, Any],
    exclude_urls: set[str] | None = None,
) -> tuple[list[TextFact], list[MetricFact], list[ConnectorStatus]]:
    """Run all enabled pluggable connectors in parallel and assign sequential fact IDs deterministically."""
    connectors_cfg = profile.get("connectors") or {}
    ordered_names = list(connectors_cfg.keys())
    raw_results: dict[str, tuple[list[TextFact], list[MetricFact], ConnectorStatus]] = {}

    def _run_one(name: str) -> tuple[str, list[TextFact], list[MetricFact], ConnectorStatus]:
        plugin = CONNECTOR_REGISTRY.get(name)
        if not plugin:
            return name, [], [], ConnectorStatus(name, "skipped", note="unknown connector plugin")
        facts, metrics, st = plugin.collect(connectors_cfg.get(name) or {}, 1, exclude_urls=exclude_urls)
        return name, facts, metrics, st

    with ThreadPoolExecutor(max_workers=max(1, min(4, len(ordered_names)))) as pool:
        for name, facts, metrics, st in pool.map(_run_one, ordered_names):
            raw_results[name] = (facts, metrics, st)

    all_facts: list[TextFact] = []
    all_metrics: list[MetricFact] = []
    statuses: list[ConnectorStatus] = []
    next_idx = 1
    next_midx = 1

    for name in ordered_names:
        facts, metrics, st = raw_results[name]
        # Automatic Xiaohongshu fallback when JustOneAPI fails and Rnote/TikHub key is configured
        if name == "justone_xhs" and st.status == "failed":
            xhs_cfg = connectors_cfg.get("justone_xhs") or {}
            for fb_name in ("rnote_xhs", "tikhub_social"):
                fb_plugin = CONNECTOR_REGISTRY.get(fb_name)
                if not fb_plugin:
                    continue
                fb_cfg = {
                    "enabled": True,
                    "platform": "xiaohongshu",
                    "keywords": xhs_cfg.get("keywords") or [],
                    "max_search_calls": min(2, int(xhs_cfg.get("max_search_calls", 2))),
                }
                fb_facts, fb_metrics, fb_st = fb_plugin.collect(fb_cfg, 1, exclude_urls=exclude_urls)
                if fb_facts:
                    st.note += f" -> auto-fallback to {fb_name} ({len(fb_facts)} facts)"
                    facts.extend(fb_facts)
                    metrics.extend(fb_metrics)
                    statuses.append(fb_st)
                    break
        for f in facts:
            f.fact_id = f"F{next_idx:03d}"
            next_idx += 1
            all_facts.append(f)
        for m in metrics:
            m.metric_id = f"M{next_midx:03d}"
            next_midx += 1
            all_metrics.append(m)
        statuses.append(st)

    return all_facts, all_metrics, statuses
