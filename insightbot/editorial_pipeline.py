"""
Editorial Pipeline — 双阶段编辑流水线

Stage 1: build_global_candidates   — 聚合 RSS 和搜索结果并校验原文发布日期
Stage 2: screen_global_candidates   — 全局初筛，站在"总编辑"视角做一轮精选
Stage 3: assign_candidates_to_categories — 单归属板块分配
Stage 4: select_for_category       — AI 板块终筛与最终标题/摘要
"""

import re
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any
from urllib.parse import urlsplit

import feedparser
import requests
from bs4 import BeautifulSoup

from .ai import chat_completion
from .ai_json import extract_json_object
from .article_freshness import (
    _parse_publication_date,
    extract_rss_publication_date,
    fetch_publication_date,
)
from .smart_brief_runner import (
    _clean_text,
    _deduplicate_candidates,
    _extract_entry_summary,
    _is_search_landing_page,
    _normalize_result_url,
    _parse_feed_url,
    _render_markdown,
    _truncate_text,
    get_selection_settings,
)

# ---------- constants ----------
FEED_FETCH_TIMEOUT_S = 15
MAX_RETRIES = 3
RETRY_DELAY_S = 5
PUBLICATION_WINDOW = timedelta(hours=24)
PUBLICATION_CHECK_WORKERS = 12

DEFAULT_GLOBAL_SELECTION_SETTINGS = {
    "max_selected_items": 10,
    "title_max_len": 50,
    "summary_max_len": 60,
    "full_context_threshold_chars": 20000,
    "batch_size": 20,
    "min_priority_score": 0.5,
}

DEFAULT_GLOBAL_SYSTEM_PROMPT = """你是一个资深营销情报官，服务于营销传播公司与品牌策略团队，站在“总编辑”视角对全局候选做初筛。

【你的职责】
从候选列表中筛选出两类内容：
1. 今天最值得进入简报的内容（对品牌营销、公关传播、广告投放、内容生态或合规风控有明确业务参考价值）
2. 暂时不确定但板块层可以继续判断的内容（有一定价值但需板块进一步确认）

【排除标准】
- 低价值软文通稿、自媒体八卦、普通人事变动、娱乐新闻
- 与营销/品牌/公关/广告/消费合规完全无关的纯技术论文、硬件参数、投融资快讯或宏观泛论
- 无具体品牌、平台、政策或数据支撑的泛泛观点评论
- 注意：不要仅因原标题带“重磅”“突发”等修饰词就排除真新闻；有价值的新闻允许入选，修饰词会在终稿阶段去除
"""


def _normalize_category_token(value: str) -> str:
    """Normalize category labels so AI responses can omit emoji/punctuation."""
    text = re.sub(r"[^\w\u4e00-\u9fff]+", "", str(value or ""))
    return text.lower()


def _resolve_category_name(raw_category: str, category_list: list[str]) -> str:
    """Map AI-returned category names to the configured category key."""
    normalized_raw = _normalize_category_token(raw_category)
    if not normalized_raw:
        return ""

    normalized_map = {
        category: _normalize_category_token(category)
        for category in category_list
    }

    for category, normalized_category in normalized_map.items():
        if normalized_raw == normalized_category:
            return category

    for category, normalized_category in normalized_map.items():
        if normalized_raw in normalized_category or normalized_category in normalized_raw:
            return category

    return ""


def _candidate_ref(index: int) -> str:
    return f"C{index + 1:03d}"


def _candidate_ref_map(candidates: list[dict]) -> dict[str, dict]:
    return {_candidate_ref(i): item for i, item in enumerate(candidates)}


def _make_candidate_ref_input(candidates: list[dict]) -> str:
    lines = []
    for i, news in enumerate(candidates):
        ref = _candidate_ref(i)
        clean_title = _clean_output_title(news.get("title", "")).replace("\n", " ").strip()
        clean_summary = str(news.get("summary", "")).replace("\n", " ").strip()
        source_hint = news.get("source_category_hint") or ",".join(news.get("source_section_hints", []) or [])
        source_name = str(news.get("source_name", "")).replace("\n", " ").strip()
        lines.append(
            f"{ref} | title: {clean_title} | summary: {clean_summary} | "
            f"source: {source_name} | source_hint: {source_hint}"
        )
    return "【候选列表】\n" + "\n".join(lines)


def _clean_output_title(value: str) -> str:
    """Remove transport/source prefixes from titles before final rendering."""
    title = re.sub(r"\s+", " ", str(value or "")).strip()
    title = re.sub(r"^\[(RSS|搜索)\]\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"^(文章频道|项目频道|招聘频道|案例频道)\s*[-－]\s*", "", title)
    return title.strip()


def _clean_summary_text(value: str, *, limit: int) -> str:
    """Normalize AI summary lines and reject explicit non-answers."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = re.sub(r"^[>\-\s]*", "", text).strip()
    text = re.sub(r"^💡\s*", "", text).strip()
    text = text.strip("*_` \t")
    if _is_explicit_empty_ai_response(text):
        return ""
    if not text:
        return ""
    return _truncate_text(text, limit=limit).strip("*_` \t")


def _clean_final_text(value: str) -> str:
    """Normalize AI final fields without truncating editorial content."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = re.sub(r"^[>\-\s]*", "", text).strip()
    return text.strip("*_` \t")


def _looks_truncated(value: str) -> bool:
    text = str(value or "").strip()
    return text.endswith(("...", "…")) or "..." in text


def _looks_like_code_fallback_summary(summary: str) -> bool:
    text = str(summary or "")
    fallback_markers = (
        "需关注其对品牌传播与消费沟通的影响",
        "需关注其对AI营销与平台运营的影响",
        "需关注其对企业合规与品牌声誉管理的影响",
        "需关注其对",
    )
    return any(marker in text for marker in fallback_markers)


def _validate_final_title(value: str, *, title_max_len: int) -> str:
    title = _clean_final_text(value)
    title = _clean_output_title(title)
    if _is_explicit_empty_ai_response(title):
        return ""
    if not title or len(title) > title_max_len or _looks_truncated(title):
        return ""
    return title


def _clean_final_summary(value: str) -> str:
    return re.sub(r"^💡\s*", "", _clean_final_text(value)).strip("*_` \t")


def _validate_final_summary(value: str, *, summary_max_len: int) -> str:
    summary = _clean_final_summary(value)
    if _is_explicit_empty_ai_response(summary):
        return ""
    if not summary or len(summary) > summary_max_len:
        return ""
    if _looks_truncated(summary) or _looks_like_code_fallback_summary(summary):
        return ""
    return summary


def _title_similarity_key(value: str) -> set[str]:
    """Small, dependency-free near-duplicate key for Chinese/English titles."""
    text = _normalize_category_token(_clean_output_title(value))
    if len(text) <= 1:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _shared_topic_markers(left: str, right: str) -> bool:
    marker_groups = (
        ("小红书", "世界杯"),
        ("claude",),
        ("openai",),
        ("豆包",),
        ("六神",),
    )
    left_lower = str(left or "").lower()
    right_lower = str(right or "").lower()
    return any(
        all(marker in left_lower and marker in right_lower for marker in group)
        for group in marker_groups
    )


def _is_similar_title(left: str, right: str, *, threshold: float = 0.7) -> bool:
    if _shared_topic_markers(left, right):
        return True
    left_key = _title_similarity_key(left)
    right_key = _title_similarity_key(right)
    if not left_key or not right_key:
        return False
    overlap = len(left_key & right_key)
    return overlap / max(1, min(len(left_key), len(right_key))) >= threshold


def _parse_score_lines(raw: str, valid_refs: set[str]) -> list[dict]:
    """Parse line output: C001 | 0.90 | reason."""
    parsed: list[dict] = []
    seen: set[str] = set()
    for line in str(raw or "").splitlines():
        match = re.search(
            r"\b(?P<ref>C\d{3})\b\s*(?:[|,，:：\-]\s*)?"
            r"(?P<score>0(?:\.\d+)?|1(?:\.0+)?|\.\d+)\s*(?:[|,，:：\-]\s*)?(?P<reason>.*)",
            line.strip(),
        )
        if not match:
            continue
        ref = match.group("ref")
        if ref not in valid_refs or ref in seen:
            continue
        try:
            score = float(match.group("score"))
        except ValueError:
            continue
        if not 0 <= score <= 1:
            continue
        parsed.append({
            "ref": ref,
            "score": score,
            "reason": match.group("reason").strip(),
        })
        seen.add(ref)
    return parsed


def _parse_assignment_lines(raw: str, valid_refs: set[str], category_list: list[str]) -> list[dict]:
    """Parse line output: C001 | category | reason."""
    parsed: list[dict] = []
    seen: set[str] = set()
    for line in str(raw or "").splitlines():
        parts = [part.strip() for part in re.split(r"\s*[|]\s*", line.strip(), maxsplit=2)]
        if len(parts) < 2:
            continue
        ref = parts[0].lstrip("-* ").strip()
        if ref not in valid_refs or ref in seen:
            continue
        category = _resolve_category_name(parts[1], category_list)
        if not category:
            continue
        parsed.append({
            "ref": ref,
            "assigned_category": category,
            "reason": parts[2] if len(parts) > 2 else "",
        })
        seen.add(ref)
    return parsed


def _parse_summary_lines(
    raw: str, valid_refs: set[str], *, summary_max_len: int, strict: bool = False
) -> dict[str, str]:
    """Parse line output: C001 | rewritten summary."""
    summaries: dict[str, str] = {}
    for line in str(raw or "").splitlines():
        parts = [part.strip() for part in re.split(r"\s*[|]\s*", line.strip(), maxsplit=1)]
        if len(parts) != 2:
            continue
        ref = parts[0].lstrip("-* ").strip()
        if ref in valid_refs and ref not in summaries:
            if strict:
                summary = _validate_final_summary(parts[1], summary_max_len=summary_max_len)
            else:
                summary = _clean_summary_text(parts[1], limit=summary_max_len)
            if summary:
                summaries[ref] = summary
    return summaries


def _parse_global_curation_lines(raw: str, valid_refs: set[str]) -> dict[str, dict]:
    """Parse line output: C001 | KEEP|DROP | reason."""
    decisions: dict[str, dict] = {}
    for line in str(raw or "").splitlines():
        parts = [part.strip() for part in re.split(r"\s*[|]\s*", line.strip(), maxsplit=2)]
        if len(parts) < 2:
            continue
        ref = parts[0].lstrip("-* ").strip()
        if ref not in valid_refs or ref in decisions:
            continue
        decision = parts[1].upper()
        if decision not in {"KEEP", "DROP"}:
            continue
        reason = parts[2] if len(parts) > 2 else ""
        decisions[ref] = {"status": decision, "reason": reason}
    return decisions


def _parse_final_edit_lines(
    raw: str,
    valid_refs: set[str],
    *,
    title_max_len: int,
    summary_max_len: int,
    rejected_keeps: dict[str, dict] | None = None,
) -> dict[str, dict]:
    """Parse decisions and optionally retain rejected KEEP drafts for validation and repair."""
    parsed: dict[str, dict] = {}
    for line in str(raw or "").splitlines():
        parts = [part.strip() for part in re.split(r"\s*[|]\s*", line.strip(), maxsplit=4)]
        if len(parts) < 2:
            continue
        ref = parts[0].lstrip("-* ").strip()
        if ref not in valid_refs or ref in parsed:
            continue
        status = parts[1].upper()
        if status not in {"KEEP", "DROP"}:
            continue
        reason = parts[4] if len(parts) > 4 else ""
        if status == "DROP":
            parsed[ref] = {
                "status": "DROP",
                "title": "",
                "summary": "",
                "reason": reason,
            }
            continue
        if len(parts) < 4:
            if rejected_keeps is not None:
                rejected_keeps[ref] = {"reason": "malformed_keep"}
            continue
        title = _validate_final_title(parts[2], title_max_len=title_max_len)
        summary = _validate_final_summary(parts[3], summary_max_len=summary_max_len)
        if not title or not summary:
            if rejected_keeps is not None:
                draft = _clean_final_summary(parts[3])
                if not title:
                    rejected_keeps[ref] = {"reason": "invalid_keep_title"}
                elif len(draft) > summary_max_len:
                    rejected_keeps[ref] = {
                        "reason": "summary_overlong",
                        "characters": len(draft),
                        "limit": summary_max_len,
                        "item": {"status": "KEEP", "title": title, "summary": draft, "reason": reason},
                    }
                else:
                    rejected_keeps[ref] = {"reason": "invalid_keep_summary"}
            continue
        parsed[ref] = {
            "status": "KEEP",
            "title": title,
            "summary": summary,
            "reason": reason,
        }
    if rejected_keeps is not None:
        for ref in parsed:
            rejected_keeps.pop(ref, None)
    return parsed


def _is_explicit_empty_ai_response(raw: str) -> bool:
    text = str(raw or "").strip().lower()
    return text in {"none", "no", "empty", "无", "无合格内容", "没有符合内容"}


def _parse_global_screen_response(
    raw: str,
    news_list: list[dict],
    *,
    selection_settings: dict[str, int],
) -> list[dict]:
    """Map minimal AI score lines back to code-owned candidates."""
    ref_map = _candidate_ref_map(news_list)
    parsed = _parse_score_lines(raw, set(ref_map))
    items: list[dict] = []
    max_items = selection_settings["max_selected_items"]
    min_score = float(selection_settings.get("min_priority_score", 0.5))

    for entry in parsed:
        if entry["score"] < min_score:
            continue
        candidate = dict(ref_map[entry["ref"]])
        candidate["priority_score"] = entry["score"]
        candidate["editorial_note"] = entry["reason"]
        items.append(candidate)
        if len(items) >= max_items:
            break

    return _normalize_global_items(items, selection_settings=selection_settings)


def _resolve_source_hint_category(candidate: dict, category_list: list[str]) -> str:
    """Resolve a fallback category using source_section_hints/source_category_hint."""
    raw_hints: list[str] = []
    if candidate.get("source_category_hint"):
        raw_hints.append(str(candidate.get("source_category_hint", "")))
    hints = candidate.get("source_section_hints", []) or []
    if isinstance(hints, str):
        raw_hints.append(hints)
    elif isinstance(hints, list):
        raw_hints.extend(str(hint) for hint in hints)

    for hint in raw_hints:
        category = _resolve_category_name(hint, category_list)
        if category and _source_hint_auto_assign_allowed(candidate, category):
            return category
    return ""


def _source_hint_auto_assign_allowed(candidate: dict, category: str) -> bool:
    """Use source hints as defaults, but require semantic evidence for broad policy feeds."""
    normalized_category = _normalize_category_token(category)
    text = _candidate_search_text(candidate)
    if "政策" not in normalized_category:
        return True

    policy_markers = (
        "政策", "监管", "法规", "规定", "条例", "合规", "标准", "意见",
        "办法", "规划", "通知", "通报", "国务院", "发改委", "工信部",
        "市场监管", "网信", "生态环境部", "央行", "证监会", "商务部", "教育部",
        "消费者权益", "高考", "涉考", "限时上锁", "限制", "两部门", "计量",
        "gov", "miit",
    )
    return any(marker.lower() in text for marker in policy_markers)


def _candidate_search_text(candidate: dict) -> str:
    """Combine stable candidate fields for category gate checks."""
    return " ".join(
        str(candidate.get(key, ""))
        for key in (
            "title",
            "summary",
            "source_name",
            "source_url",
        )
    ).lower()


def _get_final_selection_settings(config: dict) -> dict[str, int]:
    """Use existing final-selection settings; fall back to editorial settings if needed."""
    settings = get_selection_settings(config)
    ai_config = config.get("ai", {}) or {}
    if ai_config.get("selection"):
        return settings
    editorial_settings = (
        (ai_config.get("editorial_pipeline", {}) or {}).get("selection", {})
    )
    if isinstance(editorial_settings, dict):
        for key in ("max_selected_items", "title_max_len", "summary_max_len"):
            value = editorial_settings.get(key)
            if isinstance(value, int) and value > 0:
                settings[key] = value
    return settings


def _get_sections_config(config: dict) -> dict:
    return (config.get("sections", {}) or {}) if config.get("sections") else (config.get("feeds", {}) or {})


def _get_section_max_items(config: dict, category_name: str, default_max: int) -> int:
    section_cfg = _get_sections_config(config).get(category_name, {}) or {}
    if isinstance(section_cfg, dict):
        raw = section_cfg.get("max_items")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return default_max


def _get_max_total_items(config: dict) -> int | None:
    editorial_config = (config.get("ai", {}) or {}).get("editorial_pipeline", {}) or {}
    raw = editorial_config.get("max_total_items")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _get_search_config(config: dict) -> dict:
    sources = config.get("sources", {}) or {}
    if isinstance(sources.get("search"), dict):
        return sources.get("search", {}) or {}
    return config.get("search", {}) or {}


def _get_rss_sources(config: dict) -> list[dict]:
    sources = config.get("sources", {}) or {}
    rss_sources = sources.get("rss", [])
    if rss_sources:
        return [item for item in rss_sources if isinstance(item, dict)]

    sections = _get_sections_config(config)
    fallback: list[dict] = []
    for category, feed_data in sections.items():
        for raw_url in (feed_data or {}).get("rss", []) or []:
            raw_text = str(raw_url).strip()
            if not raw_text:
                continue
            fallback.append(
                {
                    "id": category,
                    "url": raw_text,
                    "enabled": True,
                    "tags": [category],
                    "section_hints": [category],
                }
            )
    return fallback


# ---------- Search: Global Candidate Supplementation ----------


class BaiduSearchBlocked(RuntimeError):
    """Baidu returned a verification page in place of search results."""


def search_global_candidates(*, config: dict, logger) -> list[dict]:
    """
    读取 config["search"]，执行搜索引擎查询，归一化为 GlobalCandidate。
    搜索引擎可插拔（baidu / duckduckgo）。

    返回 list[GlobalCandidate]，格式与 RSS 候选完全一致。
    """
    search_config = _get_search_config(config)
    if not search_config.get("enabled", False):
        return []

    provider = search_config.get("provider", "baidu")
    queries = search_config.get("queries", [])
    if not queries:
        # 自动从各板块 keywords 生成 queries
        queries = _derive_queries_from_sections(config)
        logger.info(f"🔍 搜索 query 为空，已从栏目 keywords 自动派生 {len(queries)} 条")

    all_results: list[dict] = []
    successful_queries = blocked_queries = 0
    for q in queries:
        keywords = q.get("keywords", "").strip()
        if not keywords:
            continue
        max_results = q.get("max_results", 10)
        section_hints = q.get("section_hints", [])
        if isinstance(section_hints, str):
            section_hints = [section_hints]
        elif not isinstance(section_hints, list):
            legacy_hint = str(q.get("category_hint", "")).strip()
            section_hints = [legacy_hint] if legacy_hint else []

        try:
            if provider == "baidu":
                raw_results = _search_baidu(keywords, max_results)
            elif provider == "duckduckgo":
                raw_results = _search_duckduckgo(keywords, max_results)
            else:
                logger.warning(f"⚠️ 未知搜索 provider: {provider}，跳过")
                continue

            for r in raw_results:
                normalized = _normalize_search_result(r, section_hints=section_hints)
                if normalized:
                    all_results.append(normalized)
            successful_queries += 1
            logger.info(f"🔍 [{provider}] 关键词「{keywords}」→ {len(raw_results)} 条")
        except BaiduSearchBlocked:
            blocked_queries += 1
            logger.warning(f"⚠️ [baidu] 关键词「{keywords}」→ 受阻（百度安全验证）")
        except Exception as e:
            logger.warning(f"⚠️ 搜索失败 [{keywords}]: {e}")

    # 同 link 去重
    unique = _deduplicate_candidates(all_results)
    if successful_queries:
        logger.info(f"🔍 搜索补充：{len(unique)} 条（来自 {successful_queries} 个成功 query）")
    if blocked_queries:
        logger.warning(f"⚠️ 百度搜索受阻：{blocked_queries} 个 query 返回安全验证页")
    return unique


def _derive_queries_from_sections(config: dict) -> list[dict]:
    """从各栏目 keywords 自动派生搜索 query。"""
    queries = []
    sections = _get_sections_config(config)
    for category, section_data in sections.items():
        keywords = section_data.get("keywords", [])
        if not keywords:
            continue
        keywords_str = " ".join(keywords)
        queries.append({
            "keywords": keywords_str,
            "section_hints": [category],
            "max_results": 10,
            "_auto_generated": True,
        })
    return queries


def _normalize_search_result(raw: dict, *, section_hints: list[str] | None = None) -> dict | None:
    """将搜索引擎原始结果归一化为 GlobalCandidate 格式。"""
    link = _normalize_result_url(raw.get("link", ""))
    title = raw.get("title", "").strip()
    snippet = _clean_text(raw.get("snippet", ""))
    source_name = raw.get("source", "搜索结果")

    if not link or not title:
        return None

    candidate_id = str(uuid.uuid5(uuid.NAMESPACE_URL, link)) if link else str(uuid.uuid4())

    return {
        "id": candidate_id,
        "title": f"[搜索] {title}",
        "link": link,
        "summary": snippet,
        "published_at": "",
        "source_url": link,
        "source_name": source_name,
        "source_category_hint": (section_hints or [""])[0] if section_hints else "",
        "source_section_hints": section_hints or [],
        "source_type": "search",
    }


def _search_baidu(keywords: str, max_results: int) -> list[dict]:
    """Use the Baidu results page to collect candidate article links."""
    results: list[dict] = []
    encoded_kw = requests.utils.quote(keywords)
    url = f"https://www.baidu.com/s?wd={encoded_kw}&rn={max_results}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    resp = requests.get(url, headers=headers, timeout=10)
    final_url = urlsplit(resp.url)
    soup = BeautifulSoup(resp.content, "html.parser")
    if (
        (final_url.hostname == "bioc-static.cdn.bcebos.com" and final_url.path == "/pages/ds_svcp.html")
        or (soup.title and soup.title.get_text(strip=True) == "百度安全验证")
    ):
        raise BaiduSearchBlocked
    resp.raise_for_status()

    for item in soup.select(".result, .result-op")[:max_results]:
        title_el = item.select_one("h3 a") or item.select_one("a")
        if not title_el:
            continue
        title = title_el.get_text(strip=True)
        link = title_el.get("href", "")
        # 百度搜索结果 link 通常是重定向 URL，尝试取真实 URL
        if link.startswith("/"):
            link = "https://www.baidu.com" + link

        snippet_el = item.select_one(".c-abstract") or item.select_one(".content-right_8Zs40") or item.select_one("span")
        snippet = snippet_el.get_text(strip=True) if snippet_el else ""

        if not title or not link:
            continue
        results.append({
            "title": title,
            "link": link,
            "snippet": snippet,
            "source": "baidu",
        })

    return results


def _search_duckduckgo(keywords: str, max_results: int) -> list[dict]:
    """
    使用 duckduckgo-search 搜索，复用现有 discovery/search.py 逻辑。
    """
    try:
        from ddgs import DDGS
    except ImportError:
        return []

    results: list[dict] = []
    try:
        with DDGS() as ddgs:
            for result in ddgs.text(keywords, max_results=max_results):
                title = result.get("title", "")
                link = result.get("href", "")
                snippet = result.get("body", "")
                if not title or not link:
                    continue
                results.append({
                    "title": title,
                    "link": link,
                    "snippet": snippet,
                    "source": "duckduckgo",
                })
    except Exception:
        pass
    return results


# ---------- Stage 1: Build Global Candidates ----------


def _extract_entry_image(entry) -> str:
    """Best-effort image URL extraction from an RSS entry.

    Order: media:content → media:thumbnail → image enclosure → first <img>
    in the summary HTML. Returns "" when nothing usable is found. The URL is
    carried through the pipeline by code only; AI never sees it.
    """
    for media in getattr(entry, "media_content", []) or []:
        url = str((media or {}).get("url", "") or "").strip()
        if url.startswith(("http://", "https://")):
            return url
    for thumb in getattr(entry, "media_thumbnail", []) or []:
        url = str((thumb or {}).get("url", "") or "").strip()
        if url.startswith(("http://", "https://")):
            return url
    for enclosure in getattr(entry, "enclosures", []) or []:
        enc_type = str((enclosure or {}).get("type", "") or "")
        url = str((enclosure or {}).get("href", "") or "").strip()
        if enc_type.startswith("image/") and url.startswith(("http://", "https://")):
            return url
    summary_html = str(getattr(entry, "summary", "") or "")
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', summary_html)
    if match:
        url = match.group(1).strip()
        if url.startswith(("http://", "https://")):
            return url
    return ""


def _filter_recent_candidates(candidates: list[dict], *, as_of: datetime, logger) -> list[dict]:
    if not candidates:
        return []

    cutoff = as_of - PUBLICATION_WINDOW
    recent: list[dict] = []
    html_verified = rss_fallback = old = rss_pruned_old = rss_overridden_old = future = unverified = 0
    fallback_hosts: Counter[str] = Counter()
    unverified_hosts: Counter[str] = Counter()
    to_verify: list[tuple[dict, bool, datetime | None]] = []

    for candidate in candidates:
        is_rss = candidate.get("source_type") != "search"
        rss_dt = _parse_publication_date(candidate.get("rss_published_at")) if is_rss else None
        if rss_dt is not None and rss_dt < cutoff:
            old += 1
            rss_pruned_old += 1
            continue
        to_verify.append((candidate, is_rss, rss_dt))

    if to_verify:
        with ThreadPoolExecutor(max_workers=PUBLICATION_CHECK_WORKERS) as pool:
            dates = pool.map(
                fetch_publication_date, (candidate["link"] for candidate, _, _ in to_verify)
            )
            for (candidate, is_rss, rss_dt), html_published in zip(to_verify, dates):
                cleaned = {k: v for k, v in candidate.items() if k != "rss_published_at"}
                if html_published is not None:
                    if html_published < cutoff:
                        old += 1
                        if is_rss and rss_dt is not None and cutoff <= rss_dt <= as_of:
                            rss_overridden_old += 1
                    elif html_published > as_of:
                        future += 1
                    else:
                        html_verified += 1
                        recent.append({**cleaned, "published_at": html_published.isoformat()})
                elif (
                    is_rss
                    and rss_dt is not None
                    and cutoff <= rss_dt <= as_of
                    and not _is_search_landing_page(candidate.get("link", ""))
                ):
                    rss_fallback += 1
                    fallback_hosts[(urlsplit(candidate["link"]).hostname or "unknown").lower()] += 1
                    recent.append({**cleaned, "published_at": rss_dt.isoformat()})
                else:
                    unverified += 1
                    unverified_hosts[(urlsplit(candidate["link"]).hostname or "unknown").lower()] += 1

    logger.info(
        f"🕒 原文时效校验：通过 {len(recent)}（原文核实 {html_verified}，回退RSS {rss_fallback}），"
        f"超出24小时 {old}（RSS预剪枝 {rss_pruned_old}，原文推翻RSS {rss_overridden_old}），"
        f"发布日期在未来 {future}，发布日期无法核实 {unverified}"
    )
    if fallback_hosts:
        top_fb = ", ".join(
            f"{host}:{count}" for host, count in fallback_hosts.most_common(10)
        )
        logger.info(f"ℹ️ 回退RSS日期域名分布（前10）：{top_fb}")
    if unverified_hosts:
        top_hosts = ", ".join(
            f"{host}:{count}" for host, count in unverified_hosts.most_common(10)
        )
        logger.warning(f"⚠️ 发布日期无法核实域名分布（前10）：{top_hosts}")
    return recent


def build_global_candidates(*, config: dict, logger) -> list[dict]:
    """
    聚合所有板块 RSS 源 + 搜索结果，形成统一候选池（GlobalCandidate 列表）。
    只有原文发布日期在过去 24 小时内的文章才进入候选池。
    """
    as_of = datetime.now(timezone.utc)
    all_candidates: list[dict] = []
    rss_sources = _get_rss_sources(config)
    skipped_landing_pages = 0

    for source in rss_sources:
        raw_url = str(source.get("url", "")).strip()
        url = raw_url.split("#")[0].strip()
        if not url or not bool(source.get("enabled", True)):
            continue
        section_hints = [
            str(v).strip()
            for v in source.get("section_hints", []) or []
            if str(v).strip()
        ]
        if not section_hints:
            section_hints = [
                str(v).strip()
                for v in source.get("tags", []) or []
                if str(v).strip()
            ]
        try:
            feed = _parse_feed_url(url)
            for entry in feed.entries:
                entry_link = str(getattr(entry, "link", "") or "").strip()
                if _is_search_landing_page(entry_link):
                    skipped_landing_pages += 1
                    continue

                summary = _extract_entry_summary(entry)
                candidate_id = str(uuid.uuid5(uuid.NAMESPACE_URL, entry_link or entry.title))
                rss_published = extract_rss_publication_date(entry)

                all_candidates.append({
                    "id": candidate_id,
                    "title": f"[RSS] {entry.title}",
                    "link": entry_link,
                    "summary": summary,
                    "rss_published_at": rss_published.isoformat() if rss_published else "",
                    "source_url": entry_link,
                    "source_name": getattr(entry, "author_detail", {}).get("name", url),
                    "source_category_hint": section_hints[0] if section_hints else "",
                    "source_section_hints": section_hints,
                    "source_type": "rss",
                    "image_url": _extract_entry_image(entry),
                })
            logger.info(f"✅ 全局抓取 [{source.get('id', url)}] [{url}] — {len(feed.entries)} 条")
        except Exception as e:
            logger.warning(f"⚠️ 全局抓取失败 [{url}]: {e}")

    if skipped_landing_pages:
        logger.info(f"⏭️ 已跳过非原文搜索落地页链接 {skipped_landing_pages} 条")

    search_candidates = search_global_candidates(config=config, logger=logger)
    all_candidates.extend(search_candidates)

    # 全局去重（按 link）
    unique_candidates = _deduplicate_candidates(all_candidates)
    rss_count = sum(1 for c in all_candidates if c.get("source_type") != "search")
    search_count = len(all_candidates) - rss_count
    logger.info(
        f"📦 时效校验前：RSS {rss_count} + 搜索 {search_count} = "
        f"去重后 {len(unique_candidates)} 条"
    )

    return _filter_recent_candidates(unique_candidates, as_of=as_of, logger=logger)


# ---------- Stage 2: Screen Global Candidates ----------


def _build_global_system_prompt(
    base_system_prompt: str = "",
    *,
    selection_settings: dict[str, int],
    publication_scope: str = "",
) -> str:
    max_selected_items = selection_settings["max_selected_items"]
    _ = base_system_prompt

    prompt = DEFAULT_GLOBAL_SYSTEM_PROMPT.strip()

    if publication_scope:
        prompt += f"\n\n【刊物整体栏目定位】：\n{publication_scope}"

    prompt += f"""
【输出格式】
最多 {max_selected_items} 行，每行固定为：
C001 | 0.90 | 简短筛选理由

【关键限制】
- 只输出候选 ID、0-1 分数、理由
- 不要输出标题、链接、摘要、JSON、Markdown
- 只输出分数 >= 0.50 的内容；被排除内容不要输出
- 没有符合内容时只输出 NONE"""
    return prompt


def _validate_global_screen(raw: str, *, selection_settings: dict[str, int]) -> list[dict]:
    """解析全局初筛的 AI 返回，提取 priority_score + editorial_note。"""
    try:
        data = extract_json_object(raw)
        if data is None:
            return []
        items = data.get("items", [])
        if not isinstance(items, list):
            return []
        # 标准化：补全字段，去重
        normalized = []
        seen_urls = set()
        max_items = selection_settings["max_selected_items"]
        title_max_len = selection_settings["title_max_len"]
        summary_max_len = selection_settings["summary_max_len"]

        for item in items:
            if not isinstance(item, dict):
                continue
            url = str(item.get("link", "")).strip()
            if not url or url in seen_urls:
                continue
            title = _truncate_text(item.get("title", ""), limit=title_max_len)
            summary = _truncate_text(item.get("summary", ""), limit=summary_max_len)
            if not title:
                continue
            normalized.append({
                "title": title,
                "link": url,
                "summary": summary,
                "priority_score": float(item.get("priority_score", 0.5)),
                "editorial_note": str(item.get("editorial_note", "")),
            })
            seen_urls.add(url)
            if len(normalized) >= max_items:
                break
        return normalized
    except Exception:
        return []


def screen_global_candidates(
    *,
    config: dict,
    candidates: list[dict],
    logger,
) -> dict:
    """
    全局初筛：站在"总编辑"视角对候选池做一轮精选。
    返回 {
        "ok": bool,
        "screened": list[dict],   # 通过初筛的候选
        "global_shortlist_size": int,
        "selection_mode": "full" | "chunked",
        "batches": list[dict],
        "system_prompt": str,
        "error": str | None,
    }
    """
    editorial_config = (config.get("ai", {}) or {}).get("editorial_pipeline", {})
    selection_settings = dict(DEFAULT_GLOBAL_SELECTION_SETTINGS)
    raw_settings = editorial_config.get("selection", {})
    if isinstance(raw_settings, dict):
        for key, default in DEFAULT_GLOBAL_SELECTION_SETTINGS.items():
            value = raw_settings.get(key)
            if isinstance(default, int) and isinstance(value, int) and value > 0:
                selection_settings[key] = value
            elif isinstance(default, float) and isinstance(value, (int, float)) and value > 0:
                selection_settings[key] = value

    # 计算 shortlist 目标数量：3x 全局倍率
    multiplier = editorial_config.get("global_shortlist_multiplier", 3)
    target_shortlist = selection_settings["max_selected_items"] * multiplier

    logger.info(
        f"🔍 全局初筛开始：{len(candidates)} 条候选，"
        f"目标 shortlist ~{target_shortlist} 条（{multiplier}x倍率）"
    )

    if not candidates:
        return {
            "ok": True,
            "screened": [],
            "global_shortlist_size": 0,
            "selection_mode": "empty",
            "batches": [],
            "system_prompt": "",
            "error": None,
        }

    # 构建 system prompt
    publication_scope = ""
    if editorial_config.get("inject_publication_scope_into_global", True):
        publication_scope = _build_publication_scope_summary(config)

    system_prompt = _build_global_system_prompt(
        config.get("ai", {}).get("system_prompt", ""),
        selection_settings=selection_settings,
        publication_scope=publication_scope,
    )
    input_text = _make_candidate_ref_input(candidates)

    threshold = selection_settings["full_context_threshold_chars"]
    batch_size = selection_settings["batch_size"]

    batch_results: list[dict] = []

    if len(input_text) <= threshold:
        # 全量模式
        logger.info(f"🤖 全局初筛 — 全量模式（{len(candidates)} 条）")
        result = _call_global_screen_once(
            config=config,
            news_list=candidates,
            system_prompt=system_prompt,
            selection_settings=selection_settings,
            stage_label="global_full",
            batch_no=1,
        )
        batch_results.append(result["record"])
        if not result["ok"]:
            return {
                "ok": False,
                "screened": [],
                "global_shortlist_size": 0,
                "selection_mode": "full",
                "batches": batch_results,
                "system_prompt": system_prompt,
                "error": result["error"],
            }
        screened = result["items"]
        selection_mode = "full"
    else:
        # 分片模式
        logger.info(f"🤖 全局初筛 — 分片模式（{len(candidates)} 条，{len(input_text)} chars）")
        stage_one_selected: list[dict] = []
        failed_batches: list[str] = []
        for start in range(0, len(candidates), batch_size):
            batch_news = candidates[start:start + batch_size]
            batch_no = start // batch_size + 1
            result = _call_global_screen_once(
                config=config,
                news_list=batch_news,
                system_prompt=system_prompt,
                selection_settings=selection_settings,
                stage_label="global_chunk",
                batch_no=batch_no,
            )
            batch_results.append(result["record"])
            if not result["ok"]:
                failed_batches.append(f"batch {batch_no}: {result['error']}")
                logger.warning(f"⚠️ 全局初筛批次 {batch_no} 失败，跳过该批次：{result['error']}")
                time.sleep(3)
                continue
            stage_one_selected.extend(result["items"])
            time.sleep(3)

        # 去重 + 截断到目标数量
        deduped = _normalize_global_items(stage_one_selected, selection_settings=selection_settings)
        # 取 top target_shortlist
        deduped.sort(key=lambda x: x.get("priority_score", 0), reverse=True)
        screened = deduped[:target_shortlist]
        selection_mode = "chunked"
        if not screened and failed_batches:
            return {
                "ok": False,
                "screened": [],
                "global_shortlist_size": 0,
                "selection_mode": selection_mode,
                "batches": batch_results,
                "system_prompt": system_prompt,
                "error": "; ".join(failed_batches),
            }

    logger.info(f"✅ 全局初筛完成：通过 {len(screened)} 条（模式: {selection_mode}）")
    return {
        "ok": True,
        "screened": screened,
        "global_shortlist_size": len(screened),
        "selection_mode": selection_mode,
        "batches": batch_results,
        "system_prompt": system_prompt,
        "error": None,
    }


def _call_global_screen_once(
    *,
    config: dict,
    news_list: list[dict],
    system_prompt: str,
    selection_settings: dict[str, int],
    stage_label: str,
    batch_no: int,
) -> dict:
    """对一批候选做全局初筛单次调用。"""
    input_text = _make_candidate_ref_input(news_list)
    batch_record = {
        "stage": stage_label,
        "batch_no": batch_no,
        "candidate_count": len(news_list),
        "input_chars": len(input_text),
        "raw_response": "",
        "parsed_items": [],
        "status": "pending",
    }

    for attempt in range(MAX_RETRIES):
        try:
            raw = chat_completion(
                api_url=config["ai"]["api_url"],
                api_key=config["ai"]["api_key"],
                model=config["ai"]["model"],
                system_prompt=system_prompt,
                user_text=input_text,
                temperature=0.1,
                timeout_s=120,
                json_mode=False,
            )
            items = _parse_global_screen_response(
                raw,
                news_list,
                selection_settings=selection_settings,
            )
            batch_record["raw_response"] = raw
            batch_record["parsed_items"] = items
            batch_record["status"] = "success" if items else "empty"
            if not items and not _is_explicit_empty_ai_response(raw):
                batch_record["status"] = "invalid_text"
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY_S)
                    continue
                return {
                    "ok": False,
                    "record": batch_record,
                    "items": [],
                    "error": "AI output did not match score-line contract",
                }
            return {
                "ok": True,
                "record": batch_record,
                "items": items,
                "error": None,
            }
        except Exception as e:
            batch_record["status"] = "error"
            batch_record["error"] = str(e)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY_S)
            else:
                return {
                    "ok": False,
                    "record": batch_record,
                    "items": [],
                    "error": str(e),
                }
    return {
        "ok": False,
        "record": batch_record,
        "items": [],
        "error": "unknown",
    }


def _normalize_global_items(items: list[dict], *, selection_settings: dict[str, int]) -> list[dict]:
    """对全局初筛结果去重 + 字段补全。"""
    normalized = []
    seen_urls = set()
    _ = selection_settings

    for item in items:
        if not isinstance(item, dict):
            continue
        url = _normalize_result_url(item.get("link", ""))
        if not url or url in seen_urls:
            continue
        title = _clean_output_title(item.get("title", ""))
        summary = str(item.get("summary", "")).strip()
        if not title:
            continue
        normalized_item = dict(item)
        normalized_item.update({
            "title": title,
            "link": url,
            "summary": summary,
            "priority_score": float(item.get("priority_score", 0.5)),
            "editorial_note": str(item.get("editorial_note", "")),
        })
        normalized.append(normalized_item)
        seen_urls.add(url)
    return normalized


def _build_publication_scope_summary(config: dict) -> str:
    """从 config 构建刊物整体栏目定位摘要，注入全局初筛。"""
    sections = _get_sections_config(config)
    lines = []
    for category, feed_data in sections.items():
        prompt = feed_data.get("prompt", "")
        lines.append(f"【{category}】{prompt}")
    return "\n".join(lines)


# ---------- Stage 3: Assign Candidates to Categories ----------


def assign_candidates_to_categories(
    *,
    config: dict,
    screened_candidates: list[dict],
    logger,
) -> dict:
    """
    单归属板块分配：每条候选只分配给一个最合适的板块。
    返回 {
        "ok": bool,
        "category_candidate_map": dict[str, list[dict]],
        "unassigned": list[dict],
        "error": str | None,
    }
    """
    editorial_config = (config.get("ai", {}) or {}).get("editorial_pipeline", {})
    allow_multi = editorial_config.get("allow_multi_assign", False)
    feeds = _get_sections_config(config)

    if not screened_candidates:
        return {
            "ok": True,
            "category_candidate_map": {cat: [] for cat in feeds},
            "unassigned": [],
            "error": None,
        }

    # 按 batch_size 分批分配。AI 先判断，source hint 只作 fallback。
    batch_size = editorial_config.get("assignment_batch_size", 20)
    category_map: dict[str, list[dict]] = {cat: [] for cat in feeds}
    unassigned: list[dict] = []
    category_list = list(feeds.keys())

    for start in range(0, len(screened_candidates), batch_size):
        batch = screened_candidates[start:start + batch_size]
        batch_no = start // batch_size + 1
        logger.info(f"🔀 板块分配批次 {batch_no}（{len(batch)} 条）")

        result = _assign_batch_once(
            config=config,
            candidates=batch,
            feeds=feeds,
            allow_multi=allow_multi,
            batch_no=batch_no,
        )

        for cat, assigned in result["assignments"].items():
            category_map[cat].extend(assigned)

        for candidate in result["unassigned"]:
            fallback_category = _resolve_source_hint_category(candidate, category_list)
            if fallback_category:
                assigned_candidate = dict(candidate)
                assigned_candidate["assignment_reason"] = "source_hint_fallback"
                category_map[fallback_category].append(assigned_candidate)
            else:
                unassigned.append(candidate)
        time.sleep(2)

    # 统计日志
    for cat, items in category_map.items():
        logger.info(f"  📬 【{cat}】分配了 {len(items)} 条")

    return {
        "ok": True,
        "category_candidate_map": category_map,
        "unassigned": unassigned,
        "error": None,
    }


def _assign_batch_once(
    *,
    config: dict,
    candidates: list[dict],
    feeds: dict,
    allow_multi: bool,
    batch_no: int,
) -> dict:
    """单批次板块分配。"""
    _ = allow_multi
    category_list = list(feeds.keys())
    if not category_list:
        return {"assignments": {}, "unassigned": candidates}

    input_text = _make_candidate_ref_input(candidates)

    category_lines = []
    for cat in category_list:
        prompt = feeds[cat].get("prompt", "")
        category_lines.append(f"- **{cat}**：{prompt}")
    category_text = "\n".join(category_lines)

    system_prompt = f"""你是一个板块分配助手。请将以下候选内容分配到最合适的板块。

【可用板块】：
{category_text}

【分配规则】
- 一条内容只分配给一个板块（单归属）
- 根据板块的筛选标准，选择最匹配的板块
- 若内容涉及监管机构发布或推动的广告、媒介、平台、消费品或数据合规新规/禁令/处罚，即使由科技或商业媒体转述，也优先归入政策导向板块
- 如果内容与所有板块都不匹配，返回空分配

【输出格式】
每行固定为：
C001 | 板块名称 | 简短分配理由

【关键限制】
- 只输出候选 ID、板块名称、理由
- 不要输出标题、链接、摘要、JSON、Markdown
- 没有可分配内容时只输出 NONE"""

    batch_record = {
        "stage": "assignment",
        "batch_no": batch_no,
        "candidate_count": len(candidates),
        "input_chars": len(input_text),
        "raw_response": "",
        "status": "pending",
    }

    for attempt in range(MAX_RETRIES):
        try:
            raw = chat_completion(
                api_url=config["ai"]["api_url"],
                api_key=config["ai"]["api_key"],
                model=config["ai"]["model"],
                system_prompt=system_prompt,
                user_text=input_text,
                temperature=0.1,
                timeout_s=120,
                json_mode=False,
            )
            batch_record["raw_response"] = raw
            assignments_raw = _parse_assignment_lines(
                raw,
                set(_candidate_ref_map(candidates)),
                category_list,
            )
            batch_record["status"] = "success" if assignments_raw else "empty"
            if not assignments_raw and not _is_explicit_empty_ai_response(raw):
                batch_record["status"] = "invalid_text"
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY_S)
                    continue
            break
        except Exception as e:
            batch_record["status"] = "error"
            batch_record["error"] = str(e)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY_S)
            else:
                assignments_raw = []
    else:
        assignments_raw = []

    # 构建分配映射
    result_map: dict[str, list[dict]] = {cat: [] for cat in category_list}
    assigned_indices = set()
    ref_to_index = {ref: idx for idx, ref in enumerate(_candidate_ref_map(candidates))}

    for assignment in assignments_raw:
        idx = ref_to_index.get(assignment.get("ref", ""), -1)
        cat = _resolve_category_name(assignment.get("assigned_category", ""), category_list)
        if 0 <= idx < len(candidates) and cat in result_map:
            candidate = dict(candidates[idx])
            candidate["assignment_reason"] = assignment.get("reason", "")
            result_map[cat].append(candidate)
            assigned_indices.add(idx)

    unassigned = [c for i, c in enumerate(candidates) if i not in assigned_indices]

    return {
        "assignments": result_map,
        "unassigned": unassigned,
        "record": batch_record,
    }


def _parse_assignment_response(raw: str) -> list[dict]:
    """解析板块分配 AI 返回。"""
    try:
        data = extract_json_object(raw)
        if data is None:
            return []
        items = data.get("assignments", [])
        if isinstance(items, list):
            return items
        return []
    except Exception:
        return []


# ---------- Stage 4: Per-Category Final Selection ----------


def select_for_category(
    *,
    config: dict,
    category_name: str,
    candidates: list[dict],
    logger,
):
    """板块最终输出：AI 终筛并生成标题/摘要，代码只校验和渲染。"""
    settings = _get_final_selection_settings(config)
    max_items = _get_section_max_items(config, category_name, settings["max_selected_items"])
    title_max_len = settings["title_max_len"]
    summary_max_len = settings["summary_max_len"]

    if not candidates:
        return {
            "status": "empty_candidates",
            "selected_items": [],
            "preview_markdown": "",
            "candidate_count": 0,
            "batches": [],
            "selection_mode": "ai_final_edit",
        }

    ordered_candidates = sorted(
        candidates,
        key=lambda c: float(c.get("priority_score", 0.5) or 0.5),
        reverse=True,
    )

    final_items, final_record = _final_edit_category_items(
        config=config,
        category_name=category_name,
        candidates=ordered_candidates,
        max_items=max_items,
        title_max_len=title_max_len,
        summary_max_len=summary_max_len,
    )

    if not final_items:
        return {
            "status": "empty",
            "selected_items": [],
            "preview_markdown": "",
            "candidate_count": len(candidates),
            "batches": [final_record],
            "system_prompt": final_record.get("system_prompt", ""),
            "selection_mode": "ai_final_edit",
        }

    preview_markdown = _render_markdown(category_name, final_items)
    logger.info(f"  🧩 【{category_name}】AI 最终成稿 {len(final_items)} 条")

    return {
        "status": "success",
        "selected_items": final_items,
        "preview_markdown": preview_markdown,
        "candidate_count": len(candidates),
        "batches": [final_record],
        "system_prompt": final_record.get("system_prompt", ""),
        "selection_mode": "ai_final_edit",
    }


def _final_edit_category_items(
    *,
    config: dict,
    category_name: str,
    candidates: list[dict],
    max_items: int,
    title_max_len: int,
    summary_max_len: int,
) -> tuple[list[dict], dict]:
    """Ask AI to make the final keep/drop decision and final copy."""
    input_text = _make_candidate_ref_input(candidates)
    sections = _get_sections_config(config)
    category_prompt = sections.get(category_name, {}).get("prompt", "")
    summary_target_len = max(20, summary_max_len - 10)
    system_prompt = f"""你是资深营销情报编辑。请对当前板块候选做最终终筛，并生成最终标题和摘要。

【当前板块】
{category_name}

【板块口径】
{category_prompt}

【任务】
- 从候选中保留最多 {max_items} 条；可以少于 {max_items} 条，也可以全部 DROP。
- 同一事件若有多篇报道，只保留信息量最高的一条，不要重复入选。
- 对 KEEP 项生成最终标题和最终摘要。
- 标题：{title_max_len} 字以内完整陈述句，写清“主体/法规名 + 核心动作”，去除“震惊/重磅/突发”等修饰词，禁止反问句、抒情口号（如“如何…？”“这份新规守护…”）或省略号结尾。
- 摘要：简体中文，严格控制在 {summary_target_len} 字以内（不得超过 {summary_max_len} 字），用简短两句写清“具体事件动作 + 对品牌/投放/公关的实际变化”。
- 摘要不要机械重复标题，禁止使用“启示：”“启示是”“营销人应”“品牌需重估”“需关注其对...影响”等泛泛套话。

【输出格式】
每行固定为：
C001 | KEEP | final title | final summary | reason
C002 | DROP | - | - | reason

【关键限制】
- 只能使用输入候选 ID。
- 不要输出链接、Markdown、JSON、编号列表或解释。
- 不能发明事实；链接和 Markdown 将由代码生成。
- 没有可保留内容时只输出 NONE。"""

    record = {
        "stage": "final_edit",
        "batch_no": 1,
        "candidate_count": len(candidates),
        "input_chars": len(input_text),
        "raw_response": "",
        "parsed_items": {},
        "status": "pending",
        "system_prompt": system_prompt,
    }

    ref_map = _candidate_ref_map(candidates)
    valid_refs = set(ref_map)
    parsed: dict[str, dict] = {}
    rejected_keeps: dict[str, dict] = {}

    for attempt in range(MAX_RETRIES):
        rejected_keeps.clear()
        try:
            raw = chat_completion(
                api_url=config["ai"]["api_url"],
                api_key=config["ai"]["api_key"],
                model=config["ai"]["model"],
                system_prompt=system_prompt,
                user_text=input_text,
                temperature=0.2,
                timeout_s=120,
                json_mode=False,
            )
            parsed = _parse_final_edit_lines(
                raw,
                valid_refs,
                title_max_len=title_max_len,
                summary_max_len=summary_max_len,
                rejected_keeps=rejected_keeps,
            )
            record["raw_response"] = raw
            if parsed or any("item" in rejected for rejected in rejected_keeps.values()):
                record["status"] = "success"
                break
            if _is_explicit_empty_ai_response(raw):
                record["status"] = "empty"
                break
            record["status"] = "invalid_text"
        except Exception as exc:
            record["status"] = "error"
            record["error"] = str(exc)
            record["error_type"] = type(exc).__name__
            parsed = {}
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_DELAY_S)

    repair_items = {}
    for ref, rejected in rejected_keeps.items():
        if "item" in rejected:
            repair_items[ref] = rejected.pop("item")
    if repair_items:
        repaired = _rewrite_overlong_final_summaries(
            config=config,
            items=repair_items,
            validation=rejected_keeps,
            summary_max_len=summary_max_len,
        )
        parsed.update(repaired)
    record["parsed_items"] = parsed

    keep_validation = [{"ref": ref, **finding} for ref, finding in rejected_keeps.items()]
    drop_count = sum(item["status"] == "DROP" for item in parsed.values())
    diagnostics = {
        "candidate_count": len(candidates),
        "model_drop_count": drop_count,
        "keep_validation": keep_validation,
    }

    selected_items: list[dict] = []
    for ref in ref_map:
        item = parsed.get(ref)
        if not item or item.get("status") != "KEEP":
            continue
        candidate = ref_map[ref]
        url = _normalize_result_url(candidate.get("link", ""))
        if not url:
            keep_validation.append({"ref": ref, "reason": "invalid_source_url"})
            continue
        selected_items.append({
            "title": item["title"],
            "url": url,
            "summary": item["summary"],
            "image_url": str(candidate.get("image_url", "") or ""),
        })
        if len(selected_items) >= max_items:
            break

    if not selected_items:
        if record["status"] == "error":
            diagnostics["empty_reason"] = "model_request_failed"
            diagnostics["request_error_type"] = record["error_type"]
        elif keep_validation:
            diagnostics["empty_reason"] = "keep_rejected"
        elif record["status"] == "empty":
            diagnostics["empty_reason"] = "model_returned_none"
        elif record["status"] == "invalid_text":
            diagnostics["empty_reason"] = "invalid_model_response"
        elif drop_count == len(candidates):
            diagnostics["empty_reason"] = "model_dropped_all"
        else:
            diagnostics["empty_reason"] = "model_no_keep"

    record["selected_count"] = len(selected_items)
    diagnostics["selected_count"] = len(selected_items)
    record["diagnostics"] = diagnostics
    return selected_items, record


def _rewrite_overlong_final_summaries(
    *,
    config: dict,
    items: dict[str, dict],
    validation: dict[str, dict],
    summary_max_len: int,
) -> dict[str, dict]:
    """Ask AI to shorten only the overlong KEEP summaries, preserving their refs."""
    system_prompt = f"""把已经入选的条目的摘要改写为 {summary_max_len} 字以内的简体中文。
保留原摘要的事实和具体营销影响，不添加事实，不改变原有入选决定。

【输出格式】
每行固定为：
C001 | {summary_max_len}字以内摘要

【关键限制】
- 保留输入的候选 ID；输出中的 ID 必须来自输入
- 不要输出标题、链接、JSON、Markdown
- 不要截断句子，不要用“启示：”“营销人应”“需关注其对”等套话
- 如果全部无法改写，输出 NONE"""

    pending = dict(items)
    repaired: dict[str, dict] = {}
    for attempt in range(1, MAX_RETRIES + 1):
        input_text = "\n".join(
            f"{ref} | 标题：{item['title']} | 待缩短摘要：{item['summary']}"
            for ref, item in pending.items()
        )
        try:
            raw = chat_completion(
                api_url=config["ai"]["api_url"],
                api_key=config["ai"]["api_key"],
                model=config["ai"]["model"],
                system_prompt=system_prompt,
                user_text=input_text,
                temperature=0.2,
                timeout_s=90,
                json_mode=False,
            )
            summaries = _parse_summary_lines(
                raw, set(pending), summary_max_len=summary_max_len, strict=True
            )
            failure = "model_declined" if _is_explicit_empty_ai_response(raw) else "invalid_response"
        except Exception:
            summaries = {}
            failure = "request_failed"

        for ref in pending:
            validation[ref]["repair_attempts"] = attempt
            validation[ref]["repair_status"] = "repaired" if ref in summaries else failure
        for ref, summary in summaries.items():
            repaired[ref] = {**pending.pop(ref), "summary": summary}
        if not pending:
            break
        if attempt < MAX_RETRIES:
            time.sleep(RETRY_DELAY_S)
    return repaired


def _remove_cross_category_duplicates(result: dict, seen_titles: list[str], category_name: str) -> dict:
    """Avoid repeating the same topic across sections in the final brief."""
    selected_items = []
    dropped = 0
    for item in result.get("selected_items", []) or []:
        title = item.get("title", "")
        if any(_is_similar_title(title, seen_title) for seen_title in seen_titles):
            dropped += 1
            continue
        selected_items.append(item)
        seen_titles.append(title)

    if dropped == 0:
        return result

    filtered_result = dict(result)
    filtered_result["selected_items"] = selected_items
    filtered_result["preview_markdown"] = _render_markdown(category_name, selected_items) if selected_items else ""
    filtered_result["dedupe_dropped"] = dropped
    filtered_result["status"] = "success" if selected_items else "empty"
    return filtered_result


def _curate_global_total_items(
    *,
    config: dict,
    category_results: dict[str, dict],
    max_total_items: int | None,
    logger,
) -> dict[str, dict]:
    """Ask AI total editor to curate across sections when final KEEP total exceeds max_total_items."""
    if max_total_items is None:
        return category_results

    flat_entries: list[tuple[str, int, dict]] = [
        (cat, item_idx, item)
        for cat, res in category_results.items()
        if isinstance(res, dict) and res.get("status") == "success"
        for item_idx, item in enumerate(res.get("selected_items") or [])
    ]
    if len(flat_entries) <= max_total_items:
        return category_results

    ref_entries = {_candidate_ref(idx): entry for idx, entry in enumerate(flat_entries)}
    input_text = "\n".join(
        f"{ref} | 【{cat}】 | {item.get('title', '')} | {item.get('summary', '')}"
        for ref, (cat, _, item) in ref_entries.items()
    )
    system_prompt = f"""你是资深营销情报总编辑。各板块终选目前共 {len(flat_entries)} 条，超过整期简报上限，请做最后一轮跨板块精选收口。

【任务】
- 从输入条目中保留 1 到 {max_total_items} 条（不得超过 {max_total_items} 条）。
- 尽量确保每个仍有候选的板块至少保留 1 条高价值内容，不要整栏被挤空（除非该栏条目确实明显逊色或与其他板块重复）。
- 优先淘汰跨板块同事件重复报道，以及业务/传播参考价值相对较弱的条目。

【输出格式】
每行固定为：
C001 | KEEP | 简短保留理由
C002 | DROP | 简短淘汰理由

【关键限制】
- 只能使用输入候选 ID，每条最多输出一行。
- 不要修改标题或摘要，不要输出链接、Markdown 或 JSON。"""

    kept_refs: list[str] = []
    valid_refs = set(ref_entries)
    for attempt in range(MAX_RETRIES):
        try:
            raw = chat_completion(
                api_url=config["ai"]["api_url"],
                api_key=config["ai"]["api_key"],
                model=config["ai"]["model"],
                system_prompt=system_prompt,
                user_text=input_text,
                temperature=0.1,
                timeout_s=90,
                json_mode=False,
            )
            parsed = _parse_global_curation_lines(raw, valid_refs)
            candidate_kept = [
                ref for ref in ref_entries
                if parsed.get(ref, {}).get("status") == "KEEP"
            ]
            if 1 <= len(candidate_kept) <= max_total_items:
                kept_refs = candidate_kept
                break
        except Exception as exc:
            logger.warning(f"⚠️ AI 全局总条数收口调用失败（attempt {attempt + 1}/{MAX_RETRIES}）: {exc}")
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_DELAY_S)

    if not kept_refs:
        logger.warning(f"⚠️ AI 全局总条数收口失败，保留原板块终选 {len(flat_entries)} 条")
        return category_results

    kept_keys = {(ref_entries[ref][0], ref_entries[ref][1]) for ref in kept_refs}
    rebuilt: dict[str, dict] = {}
    for cat, res in category_results.items():
        if not isinstance(res, dict) or res.get("status") != "success" or not res.get("selected_items"):
            rebuilt[cat] = res
            continue
        orig_items = res["selected_items"]
        kept = [item for idx, item in enumerate(orig_items) if (cat, idx) in kept_keys]
        if len(kept) == len(orig_items):
            rebuilt[cat] = res
            continue
        updated = dict(res)
        updated["selected_items"] = kept
        updated["preview_markdown"] = _render_markdown(cat, kept) if kept else ""
        updated["status"] = "success" if kept else "empty"
        updated["global_cap_dropped"] = len(orig_items) - len(kept)
        rebuilt[cat] = updated

    logger.info(f"📏 AI 全局总条数收口：{len(flat_entries)} -> {len(kept_refs)} 条（上限 {max_total_items}）")
    return rebuilt


# ---------- Orchestration ----------


def run_editorial_pipeline(*, config: dict, logger) -> dict:
    """
    主编流水线完整编排。
    返回完整中间结果，便于调试：
    {
        "ok": bool,
        "global_candidates": [...],
        "screened_result": {...},
        "assignment_result": {...},
        "category_results": dict[str, {...}],
        "final_markdown": str,
        "error": str | None,
    }
    """
    editorial_config = (config.get("ai", {}) or {}).get("editorial_pipeline", {})
    enabled = editorial_config.get("enabled", False)

    logger.info("=" * 40)
    logger.info("📡 Editorial Pipeline 开始")
    logger.info(f"   enabled={enabled}")
    logger.info("=" * 40)

    # Stage 1: 全局候选池
    logger.info("📦 Stage 1: 构建全局候选池")
    global_candidates = build_global_candidates(config=config, logger=logger)

    # Stage 2: 全局初筛
    logger.info("🔍 Stage 2: 全局初筛")
    screened_result = screen_global_candidates(
        config=config,
        candidates=global_candidates,
        logger=logger,
    )

    if not screened_result["ok"]:
        return {
            "ok": False,
            "global_candidates": global_candidates,
            "screened_result": screened_result,
            "assignment_result": {},
            "category_results": {},
            "final_markdown": "",
            "error": screened_result.get("error"),
        }

    # Stage 3: 板块分配
    logger.info("🔀 Stage 3: 板块分配")
    assignment_result = assign_candidates_to_categories(
        config=config,
        screened_candidates=screened_result["screened"],
        logger=logger,
    )

    # Stage 4: 板块最终精选
    logger.info("✂️  Stage 4: 板块最终精选")
    category_results: dict[str, dict] = {}

    for category in _get_sections_config(config).keys():
        cat_candidates = assignment_result["category_candidate_map"].get(category, [])
        if not cat_candidates:
            logger.info(f"  🈳 【{category}】无候选，跳过")
            continue

        logger.info(f"  ✂️  【{category}】{len(cat_candidates)} 条候选进行最终精选")
        result = select_for_category(
            config=config,
            category_name=category,
            candidates=cat_candidates,
            logger=logger,
        )
        category_results[category] = result

    category_results = _curate_global_total_items(
        config=config,
        category_results=category_results,
        max_total_items=_get_max_total_items(config),
        logger=logger,
    )

    final_blocks = []
    for category, result in category_results.items():
        if result.get("status") == "success" and result.get("preview_markdown"):
            final_blocks.append(result["preview_markdown"])
            logger.info(f"  ✅ 【{category}】最终输出 {len(result.get('selected_items', []))} 条")
        else:
            batches = result.get("batches", [])
            diagnostics = batches[0].get("diagnostics", {}) if batches else {}
            logger.info("  🚫 【%s】最终无正文 %s", category, diagnostics)

    final_markdown = "\n\n".join(final_blocks)

    return {
        "ok": True,
        "global_candidates": global_candidates,
        "screened_result": screened_result,
        "assignment_result": assignment_result,
        "category_results": category_results,
        "final_markdown": final_markdown,
        "error": None,
    }
