"""Extended pluggable data connectors aligned with Social & Commerce Data API Watch.

Implemented connectors (all emitting the unified TextFact + MetricFact protocol):
- Primary live connectors (using existing JustOneAPI token / public feeds):
  * `justone_douyin`   — Douyin video search + deterministic medians + top comments
  * `justone_wechat`   — WeChat Official Account article search (form-POST)
  * `justone_bilibili` — Bilibili video search + deterministic medians
  * `justone_commerce` — JD & Taobao product/brand landscape (L4 commerce layer)
  * `rss`              — Public RSS/Atom feeds (zero-cost, shared with InsightBot Daily)
- Pre-wired Watch-recommended primary/fallback vendor plugins (drop key in
  `~/.config/automationhub/vendors.env` or env vars to activate immediately):
  * `tikhub_social`    — TikHub Social primary/fallback (XHS / Douyin / Bilibili)
  * `rnote_xhs`        — Rnote Xiaohongshu dedicated fallback (`X-API-Key`)
  * `jzl_wechat`       — 大家啦 / 极致了 WeChat ecosystem supplement
"""

from __future__ import annotations

import datetime as dt
import email.utils
import html as html_lib
import json
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from ._usage_log import flag_low_balance, update_observed_balance
from .models import ConnectorStatus, MetricFact, TextFact
from .podcast_transcript import XiaoyuzhouTranscriptProvider

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover
    _yaml = None  # type: ignore[assignment]

TZ = ZoneInfo("Asia/Shanghai")
VENDORS_ENV = Path.home() / ".config/automationhub/vendors.env"
JUSTONE_BASE = "https://api.justoneapi.com"


def _strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_lib.unescape(str(text or ""))).strip()


def _fmt_epoch(ts: Any) -> str:
    if not ts:
        return ""
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        return dt.datetime.fromtimestamp(val, tz=TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


def load_vendor_key(env_name: str) -> str:
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    if VENDORS_ENV.is_file():
        for raw in VENDORS_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == env_name and v.strip():
                return v.strip().strip('"').strip("'")
    return ""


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


def _justone_call(
    path: str,
    params: dict[str, Any],
    token: str,
    *,
    method: str = "GET",
    timeout: int = 25,
    retry: int = 1,
) -> tuple[int, Any, str]:
    q = dict(params)
    q["token"] = token
    last_code, last_data, last_msg = -1, None, ""
    for attempt in range(retry + 1):
        if method == "POST_FORM":
            req = urllib.request.Request(
                f"{JUSTONE_BASE}{path}",
                data=urllib.parse.urlencode(q).encode("utf-8"),
                headers={
                    "User-Agent": "curl/8.7.1",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                method="POST",
            )
        else:
            url = f"{JUSTONE_BASE}{path}?{urllib.parse.urlencode(q)}"
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.7.1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        last_code = int(body.get("code", -1))
        last_data = body.get("data")
        last_msg = str(body.get("message") or "")
        if last_code in (601, 602):
            flag_low_balance("justone", f"code={last_code}")
        if last_code == 0 or last_code not in (301, 302, 303) or attempt == retry:
            return last_code, last_data, last_msg
        time.sleep(1.5)
    return last_code, last_data, last_msg


# ---------------- 1. JustOneAPI Douyin Connector ----------------

class JustOneDouyinConnector:
    """Douyin video discovery + deterministic medians + on-demand top comments (JustOneAPI)."""

    name = "justone_douyin"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        max_search = int(cfg.get("max_search_calls", 2))
        max_comment = max(0, int(cfg.get("max_comment_calls", 2)))
        page = max(1, int(cfg.get("page", 1)))
        sort_raw = str(cfg.get("sort", "general")).strip().lower()
        dy_sort = {"general": "_0", "popular": "_1", "hot": "_1", "latest": "_2", "time": "_2"}.get(sort_raw, "_0")
        days = cfg.get("days")
        dy_time = "_0"
        if days is not None:
            try:
                d_int = int(days)
                if d_int <= 1:
                    dy_time = "_1"
                elif d_int <= 7:
                    dy_time = "_7"
                elif d_int <= 182:
                    dy_time = "_182"
            except Exception:
                pass
        keywords = keywords[:max_search]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        exclude = set(exclude_urls or set())
        seen_ids: set[str] = set()
        candidates: list[dict[str, Any]] = []
        kw_rows: list[dict[str, Any]] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []

        for kw in keywords:
            try:
                code, data, msg = _justone_call(
                    "/api/douyin/search-video/v4",
                    {"keyword": kw, "page": page, "sortType": dy_sort, "publishTime": dy_time, "duration": "_0"},
                    token,
                )
                api_calls += 1
                if code != 0 or not isinstance(data, dict):
                    errors.append(f"search({kw}): code={code} {msg[:50]}")
                    continue
                est_cost += 0.10
                bdata = data.get("business_data") or []
                engs: list[int] = []
                cmts: list[int] = []
                for item in bdata:
                    if not isinstance(item, dict):
                        continue
                    inner = item.get("data") or {}
                    aweme = inner.get("aweme_info") or inner
                    if not isinstance(aweme, dict):
                        continue
                    aid = str(aweme.get("aweme_id") or "").strip()
                    if not aid:
                        continue
                    stats = aweme.get("statistics") or {}
                    digg = int(stats.get("digg_count") or 0)
                    cmt = int(stats.get("comment_count") or 0)
                    col = int(stats.get("collect_count") or 0)
                    shr = int(stats.get("share_count") or 0)
                    eng = digg + cmt + col + shr
                    engs.append(eng)
                    cmts.append(cmt)
                    url = f"https://www.douyin.com/video/{aid}"
                    if aid in seen_ids or url in exclude:
                        continue
                    seen_ids.add(aid)
                    author = (aweme.get("author") or {}).get("nickname") or "抖音用户"
                    desc = str(aweme.get("desc") or "").strip()
                    candidates.append(
                        {
                            "aweme_id": aid,
                            "url": url,
                            "keyword": kw,
                            "author": str(author)[:40],
                            "title": desc[:60] or f"抖音视频 {aid}",
                            "content": desc[:1000],
                            "published_at": _fmt_epoch(aweme.get("create_time")),
                            "likes": digg,
                            "collects": col,
                            "comments": cmt,
                            "shares": shr,
                            "engagement": eng,
                        }
                    )
                kw_rows.append(
                    {
                        "关键词": kw,
                        "样本视频数": len(engs),
                        "互动中位数(赞藏评分)": round(statistics.median(engs), 1) if engs else 0,
                        "评论中位数": round(statistics.median(cmts), 1) if cmts else 0,
                        "最高互动": max(engs) if engs else 0,
                    }
                )
            except Exception as exc:
                errors.append(f"search({kw}): {type(exc).__name__}")

        metrics: list[MetricFact] = []
        if kw_rows:
            metrics.append(
                MetricFact(
                    metric_id="M001",
                    connector=self.name,
                    title="抖音关键词视频样本互动分布（Deterministic Stats）",
                    window=f"采样日 {dt.datetime.now(TZ).strftime('%Y-%m-%d')} · JustOneAPI Douyin",
                    methodology="search-video/v4 综合排序首屏视频互动中位数，抗单条爆款失真。",
                    columns=["关键词", "样本视频数", "互动中位数(赞藏评分)", "评论中位数", "最高互动"],
                    rows=kw_rows,
                )
            )

        # Fetch comments for top videos with active discussion
        candidates.sort(key=lambda c: (c["comments"] * 3 + c["engagement"]), reverse=True)
        facts: list[TextFact] = []
        idx = start_fact_idx
        cmts_fetched = 0
        for cand in candidates[: max(5, max_comment + 3)]:
            top_cmts: list[dict[str, Any]] = []
            if cmts_fetched < max_comment and cand["comments"] > 0:
                try:
                    code, cdata, _ = _justone_call(
                        "/api/douyin/get-video-comment/v1",
                        {"awemeId": cand["aweme_id"], "cursor": 0},
                        token,
                    )
                    api_calls += 1
                    if code == 0 and isinstance(cdata, dict):
                        est_cost += 0.10
                        cmts_fetched += 1
                        for c in (cdata.get("comments") or [])[:8]:
                            if not isinstance(c, dict):
                                continue
                            txt = str(c.get("text") or "").strip()
                            if not txt:
                                continue
                            top_cmts.append(
                                {
                                    "author": str((c.get("user") or {}).get("nickname") or "抖音用户")[:30],
                                    "content": txt[:280],
                                    "likes": int(c.get("digg_count") or 0),
                                    "sub_replies": [],
                                }
                            )
                except Exception as exc:
                    errors.append(f"comment({cand['aweme_id'][:8]}): {type(exc).__name__}")

            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"抖音 · {cand['author']}",
                    title=cand["title"],
                    content=cand["content"],
                    content_level="comment_thread" if top_cmts else "full_body",
                    url=cand["url"],
                    published_at=cand["published_at"],
                    query=cand["keyword"],
                    metrics={
                        "likes": cand["likes"],
                        "collects": cand["collects"],
                        "comments": cand["comments"],
                        "shares": cand["shares"],
                        "engagement": cand["engagement"],
                    },
                    comments=top_cmts,
                )
            )
            idx += 1

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        note = f"{len(keywords)} keywords, {len(facts)} videos, {cmts_fetched} comment threads"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return facts, metrics, ConnectorStatus(self.name, status, len(facts), len(metrics), api_calls, round(est_cost, 4), note)


# ---------------- 2. JustOneAPI WeChat Official Account Connector ----------------

class JustOneWeChatConnector:
    """WeChat Official Account article discovery via JustOneAPI form-POST `/api/weixin/search-article/v1`."""

    name = "justone_wechat"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        max_search = int(cfg.get("max_search_calls", 1))
        page = max(1, int(cfg.get("page", 1)))
        keywords = keywords[:max_search]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        exclude = set(exclude_urls or set())
        seen_urls: set[str] = set()
        facts: list[TextFact] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []
        idx = start_fact_idx

        for kw in keywords:
            try:
                code, data, msg = _justone_call(
                    "/api/weixin/search-article/v1",
                    {"keyword": kw, "page": page},
                    token,
                    method="POST_FORM",
                )
                api_calls += 1
                if code != 0 or not isinstance(data, dict):
                    errors.append(f"search({kw}): code={code} {msg[:50]}")
                    continue
                est_cost += 0.80
                for box in data.get("data") or []:
                    if not isinstance(box, dict):
                        continue
                    for it in box.get("items") or []:
                        if not isinstance(it, dict):
                            continue
                        url = str(it.get("doc_url") or it.get("url") or "").strip()
                        if not url or url in seen_urls or url in exclude:
                            continue
                        seen_urls.add(url)
                        desc = _strip_tags(it.get("desc") or "")
                        title = _strip_tags(it.get("title") or "") or desc[:60]
                        raw_src = it.get("source")
                        if isinstance(raw_src, dict):
                            src = _strip_tags(raw_src.get("title") or raw_src.get("name") or "微信公众号")
                        else:
                            src = _strip_tags(raw_src or it.get("account_name") or "微信公众号")
                        facts.append(
                            TextFact(
                                fact_id=f"F{idx:03d}",
                                connector=self.name,
                                source_name=f"公众号 · {src[:36]}",
                                title=title[:150],
                                content=desc[:900],
                                content_level="search_snippet",
                                url=url,
                                published_at=_fmt_epoch(it.get("date")),
                                query=kw,
                            )
                        )
                        idx += 1
                        if len(facts) >= 8:
                            break
                    if len(facts) >= 8:
                        break
            except Exception as exc:
                errors.append(f"search({kw}): {type(exc).__name__}")

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        note = f"{len(keywords)} keywords, {len(facts)} articles"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, api_calls, round(est_cost, 4), note)


# ---------------- 3. JustOneAPI Bilibili Connector ----------------

class JustOneBilibiliConnector:
    """Bilibili long-form video discovery via JustOneAPI `/api/bilibili/search-video/v2`."""

    name = "justone_bilibili"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        max_search = int(cfg.get("max_search_calls", 2))
        page = max(1, int(cfg.get("page", 1)))
        sort_raw = str(cfg.get("sort", "general")).strip().lower()
        bili_order = {"general": "totalrank", "latest": "pubdate", "time": "pubdate", "popular": "click", "hot": "click"}.get(
            sort_raw, "totalrank"
        )
        keywords = keywords[:max_search]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        exclude = set(exclude_urls or set())
        seen_bvid: set[str] = set()
        facts: list[TextFact] = []
        kw_rows: list[dict[str, Any]] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []
        idx = start_fact_idx

        for kw in keywords:
            try:
                code, data, msg = _justone_call(
                    "/api/bilibili/search-video/v2",
                    {"keyword": kw, "page": page, "order": bili_order},
                    token,
                )
                api_calls += 1
                if code != 0 or not isinstance(data, dict):
                    errors.append(f"search({kw}): code={code} {msg[:50]}")
                    continue
                est_cost += 0.10
                inner = data.get("data") if isinstance(data.get("data"), dict) else data
                items = (inner or {}).get("result") or []
                plays: list[int] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    bvid = str(it.get("bvid") or "").strip()
                    url = str(it.get("arcurl") or (f"https://www.bilibili.com/video/{bvid}" if bvid else "")).strip()
                    if not url or (bvid and bvid in seen_bvid) or url in exclude:
                        continue
                    if bvid:
                        seen_bvid.add(bvid)
                    play = int(it.get("play") or 0)
                    fav = int(it.get("favorites") or 0)
                    rev = int(it.get("review") or 0)
                    plays.append(play)
                    if len(facts) < 8:
                        facts.append(
                            TextFact(
                                fact_id=f"F{idx:03d}",
                                connector=self.name,
                                source_name=f"B站 · {str(it.get('author') or 'UP主')[:30]}",
                                title=_strip_tags(it.get("title") or "")[:150],
                                content=_strip_tags(it.get("description") or "")[:800],
                                content_level="web_article",
                                url=url,
                                published_at=_fmt_epoch(it.get("pubdate")),
                                query=kw,
                                metrics={"plays": play, "collects": fav, "comments": rev, "engagement": play},
                            )
                        )
                        idx += 1
                kw_rows.append(
                    {
                        "关键词": kw,
                        "样本视频数": len(plays),
                        "播放中位数": round(statistics.median(plays), 1) if plays else 0,
                        "最高播放": max(plays) if plays else 0,
                    }
                )
            except Exception as exc:
                errors.append(f"search({kw}): {type(exc).__name__}")

        metrics: list[MetricFact] = []
        if kw_rows:
            metrics.append(
                MetricFact(
                    metric_id="M001",
                    connector=self.name,
                    title="B站长视频关键词样本播放分布（Deterministic Stats）",
                    window=f"采样日 {dt.datetime.now(TZ).strftime('%Y-%m-%d')} · JustOneAPI Bilibili",
                    methodology="search-video/v2 综合排序首屏样本计算播放中位数。",
                    columns=["关键词", "样本视频数", "播放中位数", "最高播放"],
                    rows=kw_rows,
                )
            )
        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        return facts, metrics, ConnectorStatus(self.name, status, len(facts), len(metrics), api_calls, round(est_cost, 4), f"{len(keywords)} keywords, {len(facts)} videos")


# ---------------- 4. JustOneAPI Commerce Connector (JD + Taobao) ----------------

class JustOneCommerceConnector:
    """Domestic E-Commerce L4 connector via JustOneAPI (JD + Taobao product/brand landscape)."""

    name = "justone_commerce"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        platforms = [str(p).lower() for p in (cfg.get("platforms") or ["jd", "taobao"])]
        max_keywords = int(cfg.get("max_keywords", 2))
        page = max(1, int(cfg.get("page", 1)))
        keywords = keywords[:max_keywords]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        facts: list[TextFact] = []
        rows: list[dict[str, Any]] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []
        idx = start_fact_idx

        for kw in keywords:
            if "jd" in platforms:
                try:
                    code, data, msg = _justone_call("/api/jd/search-item-list/v1", {"keyword": kw, "page": page}, token)
                    api_calls += 1
                    if code == 0 and isinstance(data, dict):
                        est_cost += 0.15
                        prods = data.get("products") or []
                        total = data.get("totalCount") or len(prods)
                        shops = sorted({str(p.get("shopName") or "").strip() for p in prods[:10] if p.get("shopName")})
                        rows.append(
                            {
                                "平台": "京东",
                                "关键词": kw,
                                "结果规模": total,
                                "首屏商品数": len(prods),
                                "代表店铺/品牌": "、".join(shops[:4]) or "—",
                            }
                        )
                        for p in prods[:3]:
                            pid = str(p.get("id") or "").strip()
                            if not pid:
                                continue
                            facts.append(
                                TextFact(
                                    fact_id=f"F{idx:03d}",
                                    connector=self.name,
                                    source_name=f"京东 · {str(p.get('shopName') or '店铺')[:32]}",
                                    title=str(p.get("title") or "")[:150],
                                    content=f"京东商品检索命中（关键词：{kw}；店铺：{p.get('shopName') or '—'}；类目：{p.get('cid1')}/{p.get('cid2')}）。",
                                    content_level="search_snippet",
                                    url=f"https://item.jd.com/{pid}.html",
                                    published_at=dt.datetime.now(TZ).strftime("%Y-%m-%d"),
                                    query=kw,
                                )
                            )
                            idx += 1
                    else:
                        errors.append(f"jd({kw}): code={code} {msg[:40]}")
                except Exception as exc:
                    errors.append(f"jd({kw}): {type(exc).__name__}")

            if "taobao" in platforms:
                try:
                    code, data, msg = _justone_call(
                        "/api/taobao/search-item-list/v1", {"keyword": kw, "page": page, "sort": "_sale"}, token
                    )
                    api_calls += 1
                    if code == 0 and isinstance(data, dict):
                        est_cost += 0.15
                        model = data.get("model") if isinstance(data.get("model"), dict) else {}
                        brands = [str(b.get("brandName") or "") for b in (model.get("brandList") or [])[:5] if isinstance(b, dict)]
                        items = model.get("itemList") or []
                        rows.append(
                            {
                                "平台": "淘宝",
                                "关键词": kw,
                                "结果规模": len(items),
                                "首屏商品数": len(items),
                                "代表店铺/品牌": "、".join([b for b in brands if b]) or "—",
                            }
                        )
                        for it in items[:3]:
                            if not isinstance(it, dict):
                                continue
                            iid = str(it.get("itemId") or it.get("nid") or it.get("id") or "").strip()
                            title = _strip_tags(it.get("title") or "")
                            price = it.get("price") or it.get("view_price") or ""
                            shop = it.get("nick") or it.get("shopName") or "淘宝店铺"
                            if not title:
                                continue
                            facts.append(
                                TextFact(
                                    fact_id=f"F{idx:03d}",
                                    connector=self.name,
                                    source_name=f"淘宝 · {str(shop)[:32]}",
                                    title=title[:150],
                                    content=f"淘宝销量排序商品（关键词：{kw}；标价：{price or '—'}；店铺：{shop}）。",
                                    content_level="search_snippet",
                                    url=f"https://item.taobao.com/item.htm?id={iid}" if iid else "https://s.taobao.com/",
                                    published_at=dt.datetime.now(TZ).strftime("%Y-%m-%d"),
                                    query=kw,
                                )
                            )
                            idx += 1
                    else:
                        errors.append(f"taobao({kw}): code={code} {msg[:40]}")
                except Exception as exc:
                    errors.append(f"taobao({kw}): {type(exc).__name__}")

        metrics: list[MetricFact] = []
        if rows:
            metrics.append(
                MetricFact(
                    metric_id="M001",
                    connector=self.name,
                    title="电商平台关键词供给与代表品牌快照（L4 Commerce）",
                    window=f"采样日 {dt.datetime.now(TZ).strftime('%Y-%m-%d')} · JustOneAPI Commerce",
                    methodology="平台站内商品检索快照，仅反映平台内供给与标价口径，不代表全渠道销量。",
                    columns=["平台", "关键词", "结果规模", "首屏商品数", "代表店铺/品牌"],
                    rows=rows,
                )
            )
        status = "ok" if (facts or metrics) and not errors else ("partial" if (facts or metrics) else "failed")
        return facts, metrics, ConnectorStatus(self.name, status, len(facts), len(metrics), api_calls, round(est_cost, 4), f"{len(platforms)} platforms, {len(facts)} items")


# ---------------- 5. Public RSS / Atom Connector (Zero-Cost, Shared with Daily Brief) ----------------

class RssConnector:
    """Zero-cost RSS/Atom & Podcast Shownotes connector (feedparser + stdlib XML fallback)."""

    name = "rss"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        feeds = list(cfg.get("feeds") or [])
        default_max_per_feed = int(cfg.get("max_items_per_feed", 4))
        default_max_age_days = cfg.get("max_age_days")
        default_max_chars = int(cfg.get("max_content_chars", 1500))
        if not feeds:
            return [], [], ConnectorStatus(self.name, "skipped", note="no feeds configured")

        exclude = set(exclude_urls or set())
        today = dt.datetime.now(TZ).date()
        facts: list[TextFact] = []
        errors: list[str] = []
        filtered_out = 0
        idx = start_fact_idx

        for feed in feeds:
            if isinstance(feed, dict) and not feed.get("enabled", True):
                continue
            furl = str(feed.get("url") if isinstance(feed, dict) else feed).strip()
            raw_name = str(feed.get("name") if isinstance(feed, dict) else urllib.parse.urlsplit(furl).netloc).strip()
            kind = str(feed.get("kind") or "").strip().lower() if isinstance(feed, dict) else ""
            fname = f"播客 · 《{raw_name}》" if kind == "podcast" and not raw_name.startswith("播客") else raw_name
            max_per_feed = int(feed.get("max_items", default_max_per_feed)) if isinstance(feed, dict) else default_max_per_feed
            age_days = feed.get("max_age_days", default_max_age_days) if isinstance(feed, dict) else default_max_age_days
            kw_filters = [
                str(k).strip().lower()
                for k in (feed.get("keywords") or [] if isinstance(feed, dict) else [])
                if str(k).strip()
            ]
            if not furl:
                continue
            try:
                req = urllib.request.Request(
                    furl,
                    headers={"User-Agent": "PodcastClient/1.0 (InsightBot RSS Reader)"},
                )
                with urllib.request.urlopen(req, timeout=18) as resp:
                    raw = resp.read()
                parsed_entries: list[tuple[str, str, str, str]] = []
                scan_cap = max(max_per_feed * 3, 12) if kw_filters else max(max_per_feed * 2, 6)
                try:
                    import feedparser  # type: ignore

                    fp = feedparser.parse(raw)
                    for e in (fp.entries or [])[:scan_cap]:
                        t = _strip_tags(getattr(e, "title", "") or "")
                        lnk = str(getattr(e, "link", "") or "").strip()
                        if not lnk:
                            encls = getattr(e, "enclosures", None) or []
                            if encls and isinstance(encls[0], dict):
                                lnk = str(encls[0].get("href") or "").strip()
                        content_blocks = e.get("content") if isinstance(e, dict) else getattr(e, "content", None)
                        encoded_val = ""
                        if isinstance(content_blocks, list) and content_blocks:
                            encoded_val = str((content_blocks[0] or {}).get("value") or "")
                        sum_val = str(getattr(e, "summary", "") or getattr(e, "description", "") or "")
                        best_raw = encoded_val if len(encoded_val) > len(sum_val) else sum_val
                        sm = _strip_tags(best_raw)
                        pr = str(getattr(e, "published", "") or getattr(e, "updated", "") or "")
                        parsed_entries.append((t, lnk, sm, pr))
                except Exception:
                    root = ET.fromstring(raw)
                    entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
                    for ent in entries[:scan_cap]:
                        t = _strip_tags(
                            ent.findtext("title") or ent.findtext("{http://www.w3.org/2005/Atom}title") or ""
                        )
                        lnk = (ent.findtext("link") or "").strip()
                        if not lnk:
                            link_el = ent.find("{http://www.w3.org/2005/Atom}link")
                            if link_el is not None:
                                lnk = str(link_el.attrib.get("href") or "").strip()
                        if not lnk:
                            encl_el = ent.find("enclosure")
                            if encl_el is not None:
                                lnk = str(encl_el.attrib.get("url") or "").strip()
                        cands = [
                            ent.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or "",
                            ent.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}summary") or "",
                            ent.findtext("description") or "",
                            ent.findtext("{http://www.w3.org/2005/Atom}summary") or "",
                            ent.findtext("{http://www.w3.org/2005/Atom}content") or "",
                        ]
                        best_raw = max(cands, key=len)
                        sm = _strip_tags(best_raw)
                        pr = (
                            ent.findtext("pubDate")
                            or ent.findtext("{http://www.w3.org/2005/Atom}updated")
                            or ent.findtext("{http://www.w3.org/2005/Atom}published")
                            or ""
                        )
                        parsed_entries.append((t, lnk, sm, pr))

                kept_from_feed = 0
                for title, link, summary, pub_raw in parsed_entries:
                    if kept_from_feed >= max_per_feed:
                        break
                    if not link or link in exclude:
                        continue
                    pub_date = ""
                    if pub_raw:
                        try:
                            pub_date = email.utils.parsedate_to_datetime(pub_raw).astimezone(TZ).strftime("%Y-%m-%d")
                        except Exception:
                            pub_date = pub_raw[:10]
                    if age_days is not None and pub_date and len(pub_date) == 10:
                        try:
                            ep_date = dt.date.fromisoformat(pub_date)
                            if (today - ep_date).days > int(age_days):
                                continue
                        except ValueError:
                            pass
                    if kw_filters:
                        hay = f"{title} {summary}".lower()
                        if not any(kw in hay for kw in kw_filters):
                            filtered_out += 1
                            continue
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=self.name,
                            source_name=fname[:50],
                            title=title[:180],
                            content=summary[:default_max_chars],
                            content_level="podcast_shownotes" if kind == "podcast" else "web_article",
                            url=link,
                            published_at=pub_date,
                            query=f"{kind or 'rss'}:{raw_name}",
                        )
                    )
                    idx += 1
                    kept_from_feed += 1
            except Exception as exc:
                errors.append(f"{raw_name[:20]}: {type(exc).__name__}")

        status = "ok" if facts and not errors else ("partial" if facts else ("ok" if not errors else "failed"))
        note = f"{len(feeds)} feeds, {len(facts)} items (zero cost)"
        if filtered_out:
            note += f", filtered={filtered_out}"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, len(feeds), 0.0, note)


# ---------------- 6. Watch-Recommended Key-Ready Primary & Fallback Vendor Plugins ----------------

class TikHubSocialConnector:
    """TikHub Social primary/fallback connector (XHS / Douyin / Bilibili, Bearer auth, $0.001-$0.01/call)."""

    name = "tikhub_social"
    base_url = "https://api.tikhub.io"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        api_key = load_vendor_key("TIKHUB_API_KEY")
        if not api_key:
            return (
                [],
                [],
                ConnectorStatus(
                    self.name,
                    "skipped",
                    note="TIKHUB_API_KEY 未配置（填入 ~/.config/automationhub/vendors.env 即可一键激活 XHS/抖音/B站主源与备源）",
                ),
            )
        platform = str(cfg.get("platform", "xiaohongshu")).lower()
        page = max(1, int(cfg.get("page", 1)))
        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()][: int(cfg.get("max_search_calls", 2))]
        endpoint_map = {
            "xiaohongshu": "/api/v1/xiaohongshu/app_v2/search_notes",
            "douyin": "/api/v1/douyin/search/fetch_general_search_v1",
        }
        ep = endpoint_map.get(platform)
        if not ep or not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note=f"unsupported platform or empty keywords: {platform}")

        facts: list[TextFact] = []
        api_calls = 0
        errors: list[str] = []
        idx = start_fact_idx
        for kw in keywords:
            try:
                if platform == "douyin":
                    req = urllib.request.Request(
                        f"{self.base_url}{ep}",
                        data=json.dumps({"keyword": kw, "offset": (page - 1) * 10, "count": 10}).encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                            "User-Agent": "curl/8.7.1",
                        },
                        method="POST",
                    )
                else:
                    url = f"{self.base_url}{ep}?{urllib.parse.urlencode({'keyword': kw, 'page': page})}"
                    req = urllib.request.Request(
                        url,
                        headers={"Authorization": f"Bearer {api_key}", "User-Agent": "curl/8.7.1"},
                    )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                api_calls += 1
                inner = payload.get("data") or {}
                if isinstance(inner, dict) and isinstance(inner.get("data"), dict):
                    inner = inner["data"]
                items = (inner.get("items") if isinstance(inner, dict) else None) or (
                    inner.get("data") if isinstance(inner, dict) else None
                ) or []
                for it in items[:5]:
                    if not isinstance(it, dict):
                        continue
                    note = it.get("note") or it.get("aweme_info") or it
                    if not isinstance(note, dict):
                        continue
                    nid = str(note.get("id") or note.get("note_id") or note.get("aweme_id") or "").strip()
                    if not nid:
                        continue
                    link = (
                        f"https://www.xiaohongshu.com/explore/{nid}"
                        if platform == "xiaohongshu"
                        else f"https://www.douyin.com/video/{nid}"
                    )
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=self.name,
                            source_name=f"TikHub({platform})",
                            title=str(note.get("title") or note.get("desc") or "")[:150],
                            content=str(note.get("desc") or "")[:800],
                            content_level="search_snippet",
                            url=link,
                            published_at=_fmt_epoch(note.get("timestamp") or note.get("create_time")),
                            query=kw,
                        )
                    )
                    idx += 1
            except Exception as exc:
                errors.append(f"{kw}: {type(exc).__name__}")
        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, api_calls, round(api_calls * 0.07, 4), f"{platform}, {len(facts)} items")


class RnoteXhsConnector:
    """Rnote Xiaohongshu dedicated fallback connector (`X-API-Key`, $0.01/2xx call)."""

    name = "rnote_xhs"
    base_url = "https://rnote.dev"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        api_key = load_vendor_key("RNOTE_API_KEY")
        if not api_key:
            return (
                [],
                [],
                ConnectorStatus(
                    self.name,
                    "skipped",
                    note="RNOTE_API_KEY 未配置（填入 ~/.config/automationhub/vendors.env 即可启用小红书高稳定备源）",
                ),
            )
        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()][: int(cfg.get("max_search_calls", 2))]
        page = max(1, int(cfg.get("page", 1)))
        facts: list[TextFact] = []
        api_calls = 0
        errors: list[str] = []
        idx = start_fact_idx
        for kw in keywords:
            try:
                url = f"{self.base_url}/api/v2/crawler/search/notes?{urllib.parse.urlencode({'keyword': kw, 'page': page})}"
                req = urllib.request.Request(url, headers={"X-API-Key": api_key, "User-Agent": "InsightBot-AdaptiveBrief/0.2"})
                with urllib.request.urlopen(req, timeout=25) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                api_calls += 1
                for it in ((payload.get("data") or {}).get("items") or [])[:5]:
                    note = it.get("note") if isinstance(it, dict) and isinstance(it.get("note"), dict) else it
                    if not isinstance(note, dict):
                        continue
                    nid = str(note.get("id") or note.get("note_id") or "").strip()
                    if not nid:
                        continue
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=self.name,
                            source_name=f"小红书(Rnote) · {str((note.get('user') or {}).get('nickname') or '用户')[:30]}",
                            title=str(note.get("title") or note.get("desc") or "")[:150],
                            content=str(note.get("desc") or "")[:800],
                            content_level="search_snippet",
                            url=f"https://www.xiaohongshu.com/explore/{nid}",
                            published_at=_fmt_epoch(note.get("timestamp") or note.get("time")),
                            query=kw,
                        )
                    )
                    idx += 1
            except Exception as exc:
                errors.append(f"{kw}: {type(exc).__name__}")
        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, api_calls, round(api_calls * 0.072, 4), f"{len(facts)} notes")


class JzlWeChatConnector:
    """大家啦 / 极致了 WeChat ecosystem supplement connector (activates with JZL_API_KEY)."""

    name = "jzl_wechat"
    default_endpoint = "https://www.dajiala.com/fbmain/monitor/v3/kw_search"

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        api_key = load_vendor_key("JZL_API_KEY")
        if not api_key:
            return (
                [],
                [],
                ConnectorStatus(
                    self.name,
                    "skipped",
                    note="JZL_API_KEY 未配置（填入 ~/.config/automationhub/vendors.env 即可启用大家啦/极致了微信补充源）",
                ),
            )
        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()][: int(cfg.get("max_search_calls", 2))]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        endpoint = str(cfg.get("endpoint_url") or self.default_endpoint).strip()
        period = int(cfg.get("period") or cfg.get("days") or 7)
        page = max(1, int(cfg.get("page", 1)))
        sort_raw = str(cfg.get("sort", "general")).strip().lower()
        sort_type = int(cfg.get("sort_type") or (2 if sort_raw in ("latest", "time") else 1))
        exclude = set(exclude_urls or set())
        seen_urls: set[str] = set()
        facts: list[TextFact] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []
        idx = start_fact_idx

        for kw in keywords:
            try:
                body = {
                    "kw": kw,
                    "sort_type": sort_type,
                    "mode": int(cfg.get("mode", 1)),
                    "period": period,
                    "page": page,
                    "key": api_key,
                    "any_kw": "",
                    "ex_kw": "",
                    "verifycode": load_vendor_key("JZL_VERIFY_CODE"),
                    "type": 1,
                }
                req = urllib.request.Request(
                    endpoint,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "curl/8.7.1"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                api_calls += 1
                est_cost += float(payload.get("cost_money") or 0.02)
                if payload.get("remain_money") is not None:
                    try:
                        update_observed_balance("jzl", float(payload["remain_money"]))
                    except (TypeError, ValueError):
                        pass
                if int(payload.get("code", -1)) != 0:
                    errors.append(f"{kw}: code={payload.get('code')} {str(payload.get('msg') or '')[:40]}")
                    continue
                for it in (payload.get("data") or [])[:5]:
                    if not isinstance(it, dict):
                        continue
                    title = _strip_tags(it.get("title") or "")
                    link = str(it.get("url") or it.get("short_link") or "").strip()
                    if not title or not link or link in exclude or link in seen_urls:
                        continue
                    seen_urls.add(link)
                    wx_name = str(it.get("wx_name") or "微信公众号")[:36]
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=self.name,
                            source_name=f"公众号(极致了) · {wx_name}",
                            title=title[:150],
                            content=_strip_tags(it.get("content") or it.get("digest") or "")[:900],
                            content_level="search_snippet",
                            url=link,
                            published_at=_fmt_epoch(it.get("publish_time")),
                            query=kw,
                            metrics={
                                "reads": int(it.get("read") or 0),
                                "likes": int(it.get("praise") or 0),
                                "looking": int(it.get("looking") or 0),
                            },
                        )
                    )
                    idx += 1
            except Exception as exc:
                errors.append(f"{kw}: {type(exc).__name__}")
        status = "ok" if (facts or (api_calls > 0 and not errors)) else ("partial" if api_calls > 0 else "failed")
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, api_calls, round(est_cost, 4), f"{len(facts)} wechat articles")


class _JustOneGenericSearchConnector:
    """Reusable JustOneAPI search connector for Weibo, Zhihu, TikTok, YouTube, Reddit, Twitter, Instagram."""

    def __init__(
        self,
        *,
        name: str,
        label: str,
        endpoint: str,
        unit_cost: float,
        param_builder: Any,
        item_parser: Any,
    ) -> None:
        self.name = name
        self.label = label
        self.endpoint = endpoint
        self.unit_cost = unit_cost
        self._param_builder = param_builder
        self._item_parser = item_parser

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")
        token = _load_justone_token()
        if not token:
            return [], [], ConnectorStatus(self.name, "skipped", note="JUSTONEAPI_TOKEN unavailable")

        keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
        max_search = int(cfg.get("max_search_calls", 2))
        keywords = keywords[:max_search]
        if not keywords:
            return [], [], ConnectorStatus(self.name, "skipped", note="no keywords configured")

        exclude = set(exclude_urls or set())
        seen_urls: set[str] = set()
        facts: list[TextFact] = []
        api_calls = 0
        est_cost = 0.0
        errors: list[str] = []
        idx = start_fact_idx

        for kw in keywords:
            try:
                params = self._param_builder(kw, cfg)
                code, data, msg = _justone_call(self.endpoint, params, token)
                api_calls += 1
                if code != 0 or data is None:
                    errors.append(f"search({kw}): code={code} {msg[:50]}")
                    continue
                est_cost += self.unit_cost
                for parsed in self._item_parser(data, kw)[:8]:
                    url = str(parsed.get("url") or "").strip()
                    if url and (url in exclude or url in seen_urls):
                        continue
                    if url:
                        seen_urls.add(url)
                    facts.append(
                        TextFact(
                            fact_id=f"F{idx:03d}",
                            connector=self.name,
                            source_name=f"{self.label} · {str(parsed.get('author') or self.label)[:36]}",
                            title=str(parsed.get("title") or "")[:160],
                            content=str(parsed.get("content") or "")[:1000],
                            content_level="search_snippet",
                            url=url,
                            published_at=str(parsed.get("published_at") or ""),
                            query=kw,
                            metrics=dict(parsed.get("metrics") or {}),
                        )
                    )
                    idx += 1
            except Exception as exc:
                errors.append(f"search({kw}): {type(exc).__name__}")

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        note = f"{len(keywords)} keywords, {len(facts)} items"
        if errors:
            note += f"; errors: {'; '.join(errors[:2])}"
        return facts, [], ConnectorStatus(self.name, status, len(facts), 0, api_calls, round(est_cost, 4), note)


def _extract_list(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for k in keys:
        val = data.get(k)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
        if isinstance(val, dict):
            for subk in keys:
                subv = val.get(subk)
                if isinstance(subv, list):
                    return [x for x in subv if isinstance(x, dict)]
    return []


def _weibo_params(kw: str, cfg: dict[str, Any]) -> dict[str, Any]:
    page = max(1, int(cfg.get("page", 1)))
    days = int(cfg.get("days") or 30)
    end_dt = dt.datetime.now(TZ)
    start_dt = end_dt - dt.timedelta(days=max(1, days))
    return {
        "q": kw,
        "page": page,
        "startDate": start_dt.strftime("%Y-%m-%d"),
        "startHour": 0,
        "endDate": end_dt.strftime("%Y-%m-%d"),
        "endHour": 23,
    }


def _weibo_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "statuses", "cards", "list", "data", "items"):
        mblog = it.get("mblog") if isinstance(it.get("mblog"), dict) else it
        if not isinstance(mblog, dict):
            continue
        mid = str(mblog.get("id") or mblog.get("mid") or mblog.get("bid") or "").strip()
        txt = _strip_tags(mblog.get("text_raw") or mblog.get("text") or "")
        if not txt and not mid:
            continue
        user = mblog.get("user") if isinstance(mblog.get("user"), dict) else {}
        uid = str(user.get("id") or "").strip()
        url = str(mblog.get("url") or (f"https://weibo.com/{uid}/{mid}" if uid and mid else f"https://m.weibo.cn/detail/{mid}" if mid else ""))
        out.append(
            {
                "author": user.get("screen_name") or "微博用户",
                "title": txt[:70] or f"微博 {mid}",
                "content": txt[:1000],
                "url": url,
                "published_at": str(mblog.get("created_at") or "")[:10],
                "metrics": {
                    "likes": int(mblog.get("attitudes_count") or 0),
                    "comments": int(mblog.get("comments_count") or 0),
                    "shares": int(mblog.get("reposts_count") or 0),
                },
            }
        )
    return out


def _zhihu_params(kw: str, cfg: dict[str, Any]) -> dict[str, Any]:
    page = max(1, int(cfg.get("page", 1)))
    return {"keyword": kw, "offset": (page - 1) * 20, "limit": 20}


def _zhihu_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "data", "items", "results"):
        obj = it.get("object") if isinstance(it.get("object"), dict) else it
        if not isinstance(obj, dict):
            continue
        title = _strip_tags(obj.get("title") or (obj.get("question") or {}).get("name") or "")
        body = _strip_tags(obj.get("excerpt") or obj.get("content") or obj.get("description") or "")
        url = str(obj.get("url") or "").strip()
        if url.startswith("https://api.zhihu.com/answers/"):
            aid = url.rsplit("/", 1)[-1]
            qid = str((obj.get("question") or {}).get("id") or "").strip()
            if qid:
                url = f"https://www.zhihu.com/question/{qid}/answer/{aid}"
        if not title and not body:
            continue
        author = (obj.get("author") or {}).get("name") if isinstance(obj.get("author"), dict) else "知乎用户"
        out.append(
            {
                "author": author or "知乎用户",
                "title": title[:150] or body[:60],
                "content": body[:1000],
                "url": url,
                "published_at": _fmt_epoch(obj.get("updated_time") or obj.get("created_time")),
                "metrics": {
                    "likes": int(obj.get("voteup_count") or 0),
                    "comments": int(obj.get("comment_count") or 0),
                },
            }
        )
    return out


def _tiktok_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "data", "aweme_list", "items", "list"):
        aweme = it.get("item") or it.get("aweme_info") or it
        if not isinstance(aweme, dict):
            continue
        aid = str(aweme.get("aweme_id") or aweme.get("id") or "").strip()
        desc = str(aweme.get("desc") or "").strip()
        if not aid and not desc:
            continue
        author = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
        uid = str(author.get("unique_id") or author.get("uniqueId") or "user").strip()
        stats = aweme.get("statistics") or aweme.get("stats") or {}
        out.append(
            {
                "author": author.get("nickname") or uid,
                "title": desc[:80] or f"TikTok {aid}",
                "content": desc[:1000],
                "url": f"https://www.tiktok.com/@{uid}/video/{aid}" if aid else "",
                "published_at": _fmt_epoch(aweme.get("create_time") or aweme.get("createTime")),
                "metrics": {
                    "plays": int(stats.get("play_count") or stats.get("playCount") or 0),
                    "likes": int(stats.get("digg_count") or stats.get("diggCount") or 0),
                    "comments": int(stats.get("comment_count") or stats.get("commentCount") or 0),
                },
            }
        )
    return out


def _youtube_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "contents", "videos", "items", "data", "results"):
        vid = it.get("video") if isinstance(it.get("video"), dict) else it
        if not isinstance(vid, dict):
            continue
        video_id = str(vid.get("videoId") or vid.get("id") or "").strip()
        title = str(vid.get("title") or "").strip()
        if not video_id and not title:
            continue
        author = (vid.get("author") or {}).get("title") if isinstance(vid.get("author"), dict) else str(vid.get("channelName") or "YouTube")
        desc = str(vid.get("descriptionSnippet") or vid.get("description") or "").strip()
        out.append(
            {
                "author": author,
                "title": title[:150] or f"YouTube {video_id}",
                "content": desc[:900],
                "url": f"https://www.youtube.com/watch?v={video_id}" if video_id else "",
                "published_at": str(vid.get("publishedTimeText") or vid.get("publishedAt") or "")[:20],
                "metrics": {"views": (vid.get("stats") or {}).get("views") or vid.get("viewCount") or ""},
            }
        )
    return out


def _reddit_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "posts", "children", "items", "data", "results"):
        post = it.get("data") if isinstance(it.get("data"), dict) else it
        if not isinstance(post, dict):
            continue
        title = str(post.get("title") or "").strip()
        body = str(post.get("selftext") or post.get("body") or post.get("content") or "").strip()
        permalink = str(post.get("permalink") or "").strip()
        url = str(post.get("url") or (f"https://www.reddit.com{permalink}" if permalink.startswith("/") else "")).strip()
        if not title and not body:
            continue
        sub = str(post.get("subreddit_name_prefixed") or post.get("subreddit") or "Reddit").strip()
        out.append(
            {
                "author": sub,
                "title": title[:160],
                "content": body[:1000] or title,
                "url": url,
                "published_at": _fmt_epoch(post.get("created_utc") or post.get("created")),
                "metrics": {
                    "score": int(post.get("score") or post.get("ups") or 0),
                    "comments": int(post.get("num_comments") or 0),
                },
            }
        )
    return out


def _twitter_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "tweets", "timeline", "items", "data", "results"):
        tid = str(it.get("tweet_id") or it.get("id_str") or it.get("id") or "").strip()
        text = str(it.get("full_text") or it.get("text") or "").strip()
        if not text and not tid:
            continue
        user = it.get("user") or it.get("author") or {}
        handle = str((user.get("screen_name") if isinstance(user, dict) else "") or it.get("screen_name") or "").strip()
        url = f"https://x.com/{handle or 'i'}/status/{tid}" if tid else ""
        out.append(
            {
                "author": f"@{handle}" if handle else "X User",
                "title": text[:80] or f"Tweet {tid}",
                "content": text[:1000],
                "url": url,
                "published_at": str(it.get("created_at") or "")[:16],
                "metrics": {
                    "likes": int(it.get("favorite_count") or it.get("likes") or 0),
                    "retweets": int(it.get("retweet_count") or it.get("retweets") or 0),
                    "replies": int(it.get("reply_count") or it.get("replies") or 0),
                },
            }
        )
    return out


def _instagram_parse(data: Any, kw: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in _extract_list(data, "items", "users", "posts", "hashtags", "data", "results"):
        uname = str(it.get("username") or (it.get("user") or {}).get("username") or "").strip()
        code = str(it.get("code") or it.get("shortcode") or "").strip()
        caption = it.get("caption")
        cap_txt = caption.get("text") if isinstance(caption, dict) else str(caption or it.get("full_name") or it.get("name") or "")
        url = f"https://www.instagram.com/p/{code}/" if code else (f"https://www.instagram.com/{uname}/" if uname else "")
        if not cap_txt and not uname and not code:
            continue
        out.append(
            {
                "author": f"@{uname}" if uname else "Instagram",
                "title": str(cap_txt or uname or code)[:120],
                "content": str(cap_txt)[:900],
                "url": url,
                "published_at": _fmt_epoch(it.get("taken_at") or it.get("timestamp")),
                "metrics": {
                    "likes": int(it.get("like_count") or 0),
                    "comments": int(it.get("comment_count") or 0),
                },
            }
        )
    return out


class BookPoolConnector:
    """Zero-cost local evergreen book-card rotation connector (`book_cards.yaml`).

    Tracks full-history `used_pool_ids` (passed via `cfg["used_pool_ids"]` from `memory.json`)
    so books never repeat until the entire pool has cycled cleanly.
    """

    name = "book_pool"

    @staticmethod
    def _load_cards(cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        inline_cards = cfg.get("cards")
        if isinstance(inline_cards, list) and inline_cards:
            return [c for c in inline_cards if isinstance(c, dict)], "inline"

        raw_path = str(cfg.get("cards_path") or "").strip()
        if not raw_path and cfg.get("project_dir"):
            raw_path = str(Path(str(cfg["project_dir"])) / "book_cards.yaml")
        if not raw_path:
            return [], "missing_path"

        path = Path(raw_path).expanduser()
        if not path.is_file():
            return [], f"not_found:{path.name}"
        if _yaml is None:
            return [], "pyyaml_unavailable"

        loaded = _yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_list = loaded.get("books") or loaded.get("cards") or []
        elif isinstance(loaded, list):
            raw_list = loaded
        else:
            raw_list = []
        return [c for c in raw_list if isinstance(c, dict)], str(path.name)

    @staticmethod
    def _format_card_content(card: dict[str, Any]) -> str:
        title = str(card.get("title") or "").strip()
        author = str(card.get("author") or "").strip()
        year = str(card.get("year") or "").strip()
        pillar = str(card.get("pillar") or "").strip()
        header = f"《{title}》" + (f"（{author}" + (f", {year}" if year else "") + "）" if author else "")
        lines = [header]
        if pillar:
            lines.append(f"支柱：{pillar}")
        angle = str(card.get("counterintuitive_angle") or "").strip()
        if angle:
            lines.append(f"反常识切口：{angle}")
        insights = [str(x).strip() for x in (card.get("core_insights") or []) if str(x).strip()]
        if insights:
            lines.append("核心洞见：")
            for ins in insights[:5]:
                lines.append(f"- {ins}")
        prompts = [str(x).strip() for x in (card.get("xhs_angle_prompts") or []) if str(x).strip()]
        if prompts:
            lines.append("小红书选题切口参考：")
            for p in prompts[:3]:
                lines.append(f"- {p}")
        note = str(card.get("compliance_note") or "").strip()
        if note:
            lines.append(f"口径提醒：{note}")
        return "\n".join(lines).strip()[:1600]

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")

        cards, src_label = self._load_cards(cfg)
        if not cards:
            return [], [], ConnectorStatus(self.name, "skipped", note=f"no book cards available ({src_label})")

        max_cards = max(1, min(4, int(cfg.get("max_cards", 2))))
        pillar_filter = {str(p).strip() for p in (cfg.get("pillars") or []) if str(p).strip()}
        used_ids = {str(x).strip() for x in (cfg.get("used_pool_ids") or []) if str(x).strip()}
        exclude = set(exclude_urls or set())

        normalized: list[dict[str, Any]] = []
        for idx_c, raw in enumerate(cards, start=1):
            bid = str(raw.get("id") or f"book-{idx_c:02d}").strip()
            title = str(raw.get("title") or "").strip()
            if not title:
                continue
            if pillar_filter and str(raw.get("pillar") or "").strip() not in pillar_filter:
                continue
            normalized.append({**raw, "id": bid, "title": title})

        if not normalized:
            return [], [], ConnectorStatus(self.name, "skipped", note="no matching book cards after filter")

        unused = [
            c
            for c in normalized
            if c["id"] not in used_ids and (str(c.get("url") or f"book://{c['id']}") not in exclude)
        ]
        cycle_reset = False
        if not unused:
            # Clean full-pool rotation once every card has been used
            cycle_reset = True
            unused = list(normalized)

        picked = unused[:max_cards]
        facts: list[TextFact] = []
        idx = start_fact_idx
        for card in picked:
            bid = card["id"]
            title = card["title"]
            author = str(card.get("author") or "").strip()
            year = str(card.get("year") or "").strip()
            pillar = str(card.get("pillar") or "").strip()
            url = str(card.get("url") or "").strip() or f"book://{bid}"
            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"书单 · 《{title}》"[:50],
                    title=f"《{title}》" + (f" · {author}" if author else ""),
                    content=self._format_card_content(card),
                    content_level="book_card",
                    url=url,
                    published_at=year,
                    query=f"book_pool:{pillar or 'evergreen'}",
                    metrics={
                        "book_id": bid,
                        "pillar": pillar,
                        "cycle_reset": cycle_reset,
                    },
                )
            )
            idx += 1

        note = f"{len(facts)}/{len(normalized)} book cards (zero cost" + (", cycle_reset" if cycle_reset else "") + ")"
        return facts, [], ConnectorStatus(self.name, "ok", len(facts), 0, 0, 0.0, note)


EXTENDED_CONNECTORS = {
    "justone_douyin": JustOneDouyinConnector(),
    "justone_wechat": JustOneWeChatConnector(),
    "justone_bilibili": JustOneBilibiliConnector(),
    "justone_commerce": JustOneCommerceConnector(),
    "justone_weibo": _JustOneGenericSearchConnector(
        name="justone_weibo",
        label="微博",
        endpoint="/api/weibo/search-all/v2",
        unit_cost=0.10,
        param_builder=_weibo_params,
        item_parser=_weibo_parse,
    ),
    "justone_zhihu": _JustOneGenericSearchConnector(
        name="justone_zhihu",
        label="知乎",
        endpoint="/api/zhihu/search/v1",
        unit_cost=0.20,
        param_builder=_zhihu_params,
        item_parser=_zhihu_parse,
    ),
    "justone_tiktok": _JustOneGenericSearchConnector(
        name="justone_tiktok",
        label="TikTok",
        endpoint="/api/tiktok/search-post/v1",
        unit_cost=0.10,
        param_builder=lambda kw, cfg: {"keyword": kw, "page": max(1, int(cfg.get("page", 1)))},
        item_parser=_tiktok_parse,
    ),
    "justone_youtube": _JustOneGenericSearchConnector(
        name="justone_youtube",
        label="YouTube",
        endpoint="/api/youtube/search/v1",
        unit_cost=0.10,
        param_builder=lambda kw, cfg: {"q": kw},
        item_parser=_youtube_parse,
    ),
    "justone_reddit": _JustOneGenericSearchConnector(
        name="justone_reddit",
        label="Reddit",
        endpoint="/api/reddit/search/v1",
        unit_cost=0.10,
        param_builder=lambda kw, cfg: {"query": kw},
        item_parser=_reddit_parse,
    ),
    "justone_twitter": _JustOneGenericSearchConnector(
        name="justone_twitter",
        label="X/Twitter",
        endpoint="/api/twitter/search/v1",
        unit_cost=0.10,
        param_builder=lambda kw, cfg: {"query": kw},
        item_parser=_twitter_parse,
    ),
    "justone_instagram": _JustOneGenericSearchConnector(
        name="justone_instagram",
        label="Instagram",
        endpoint="/api/instagram/general-search/v1",
        unit_cost=0.10,
        param_builder=lambda kw, cfg: {"query": kw},
        item_parser=_instagram_parse,
    ),
    "rss": RssConnector(),
    "xiaoyuzhou_podcast": XiaoyuzhouTranscriptProvider(),
    "book_pool": BookPoolConnector(),
    "tikhub_social": TikHubSocialConnector(),
    "rnote_xhs": RnoteXhsConnector(),
    "jzl_wechat": JzlWeChatConnector(),
}
