"""Read original publication dates from article pages."""

import calendar
import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from . import safe_http

_BRIEF_TIMEZONE = ZoneInfo("Asia/Shanghai")
_PUBLICATION_META = (
    'meta[property="article:published_time"], meta[property="og:published_time"], '
    'meta[name="pubdate" i], meta[name="publishdate" i], meta[name="parsely-pub-date" i], '
    'head meta[itemprop~="datePublished"]'
)
_ARTICLE_PUBLICATION = 'time[itemprop~="datePublished"], meta[itemprop~="datePublished"]'
_NON_ARTICLE_REGIONS = ("aside", "footer", "nav")
_ARTICLE_TYPES = {
    "Article", "NewsArticle", "BlogPosting", "Report", "ReportageNewsArticle",
    "AnalysisNewsArticle", "OpinionNewsArticle",
}
_WOSHIPM_ARTICLE_SCHEMA = re.compile(
    r'^\s*\{\s*"@context"\s*:\s*"https?://schema\.org/?"\s*,\s*"@type"\s*:\s*"Article"\s*,'
)
_WOSHIPM_PUBLISHED_LINE = re.compile(
    r'^[ \t]*"datePublished"[ \t]*:[ \t]*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"'
    r'[ \t]*,[ \t]*\r?\n[ \t]*"commentCount"[ \t]*:',
    re.MULTILINE,
)
_ARTICLE_FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_HYPHEN_DATE_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})-(\d{2}:\d{2}(?::\d{2})?)$")
_SPACED_TZ_OFFSET = re.compile(r"\s+([+-]\d{2}):?(\d{2})$")
_RFC2822_UTC_UNKNOWN_OFFSET = re.compile(r"(?:^|\s)-0000$")


def _parse_publication_date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    value = _HYPHEN_DATE_TIME.sub(r"\1 \2", value)
    value = _SPACED_TZ_OFFSET.sub(r"\1:\2", value)
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        published = datetime.fromisoformat(value)
    except ValueError:
        return None
    # A date without a time is only as fresh as the start of that day.
    return published if published.tzinfo else published.replace(tzinfo=_BRIEF_TIMEZONE)


def parse_rss_date(value: object) -> datetime | None:
    """Parse an RSS/Atom publication timestamp string with timezone awareness."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parsed = _parse_publication_date(text)
    if parsed is not None:
        return parsed
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is not None:
        return parsed
    if _RFC2822_UTC_UNKNOWN_OFFSET.search(text):
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.replace(tzinfo=_BRIEF_TIMEZONE)


def _parsed_struct_to_utc(value: object) -> datetime | None:
    if not isinstance(value, (time.struct_time, tuple)) or len(value) < 6:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(value[:9]), tz=timezone.utc)
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def extract_rss_publication_date(entry: Any) -> datetime | None:
    """Extract publication timestamp from a feedparser entry."""
    for attr in ("published",):
        raw = getattr(entry, attr, None)
        if isinstance(raw, str):
            parsed = parse_rss_date(raw)
            if parsed is not None:
                return parsed
    for attr in ("published_parsed",):
        parsed = _parsed_struct_to_utc(getattr(entry, attr, None))
        if parsed is not None:
            return parsed
    for attr in ("updated",):
        raw = getattr(entry, attr, None)
        if isinstance(raw, str):
            parsed = parse_rss_date(raw)
            if parsed is not None:
                return parsed
    return _parsed_struct_to_utc(getattr(entry, "updated_parsed", None))


def _page_identity(url: str, *, base: str) -> tuple | None:
    try:
        parts = urlsplit(urljoin(base, url))
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    # Keep parameters that may identify an article, such as ?id=123.
    query = sorted((key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                   if not key.lower().startswith("utm_"))
    return parts.netloc.lower(), parts.path.rstrip("/") or "/", tuple(query)


def _structured_publication_dates(soup: BeautifulSoup, url: str) -> set[datetime]:
    pages = {_page_identity(url, base=url)}
    canonical = soup.select_one('head link[rel~="canonical"][href]')
    if canonical:
        pages.add(_page_identity(canonical["href"], base=url))
    pages.discard(None)

    dates = set()
    for script in soup.select('script[type="application/ld+json"]'):
        if script.find_parent(_NON_ARTICLE_REGIONS):
            continue
        try:
            data = json.loads(script.get_text())
        except (ValueError, RecursionError):
            continue
        nodes = data if isinstance(data, list) else [data]
        for root in nodes:
            if not isinstance(root, dict):
                continue
            graph = root.get("@graph")
            for node in [root, *(graph if isinstance(graph, list) else [])]:
                if not isinstance(node, dict):
                    continue
                node_type = node.get("@type")
                types = node_type if isinstance(node_type, list) else [node_type]
                if not any(isinstance(t, str) and t in _ARTICLE_TYPES for t in types):
                    continue
                identity = node.get("url") or node.get("mainEntityOfPage") or node.get("@id")
                if isinstance(identity, dict):
                    identity = identity.get("@id") or identity.get("url")
                if isinstance(identity, str) and identity.strip():
                    if _page_identity(identity, base=url) not in pages:
                        continue
                published = _parse_publication_date(node.get("datePublished"))
                if published is not None:
                    dates.add(published)
    return dates


def _woshipm_publication_date(soup: BeautifulSoup) -> datetime | None:
    bylines = soup.select(".article--wrapper .artilce--meta2 .meta--sup > time", limit=2)
    if len(bylines) != 1 or bylines[0].find_parent(_NON_ARTICLE_REGIONS):
        return None
    byline = bylines[0]
    byline_date = _parse_publication_date(byline.get("datetime") or byline.get_text(strip=True))
    if byline_date is None or byline.get("datetime"):
        return byline_date

    # A headline may contain unescaped quotes in this publisher's Article JSON-LD.
    # Recover the timestamp only from that template and corroborate its day in the byline.
    exact_dates = set()
    for script in soup.select('head script[type="application/ld+json"]'):
        markup = script.get_text()
        if not _WOSHIPM_ARTICLE_SCHEMA.match(markup):
            continue
        if re.search(r'"(?:mainEntityOfPage|url|@id)"\s*:', markup):
            continue
        try:
            json.loads(markup)
        except (ValueError, RecursionError):
            times = _WOSHIPM_PUBLISHED_LINE.findall(markup)
            if len(times) > 1:
                return None
            if len(times) == 1:
                published = _parse_publication_date(times[0])
                if published is not None:
                    exact_dates.add(published)
    if not exact_dates:
        return byline_date
    if len(exact_dates) != 1:
        return None
    published = next(iter(exact_dates))
    return published if published.date() == byline_date.date() else None


def _publisher_publication_date(soup: BeautifulSoup, url: str) -> datetime | None:
    page = urlsplit(url)
    if page.hostname in {"www.chinanews.com.cn", "chinanews.com.cn"} and re.fullmatch(
        r"/[^/]+/\d{4}/\d{2}-\d{2}/\d+\.shtml", page.path
    ):
        selector = "#BaiduSpider #pubtime_baidu"
    elif page.hostname in {"www.gov.cn", "gov.cn"} and re.fullmatch(
        r"/(?:zhengce|gongbao)/(?:[^/]+/)*content_\d+\.html?", page.path
    ):
        selector = 'head meta[name="firstpublishedtime" i]'
    elif page.hostname in {"www.meihua.info", "meihua.info"} and re.fullmatch(
        r"/shots/\d+/?", page.path
    ):
        selector = ".shots-info-content .title-group .info > .info-item > span"
    elif page.hostname in {"www.meihua.info", "meihua.info"} and re.fullmatch(
        r"/article/\d+/?", page.path
    ):
        selector = "article.article-detail > header .subinfo .info > .info-item > span"
    elif page.hostname in {"www.woshipm.com", "woshipm.com"} and re.fullmatch(
        r"/[^/]+/\d+\.html", page.path
    ):
        return _woshipm_publication_date(soup)
    else:
        return None

    dates = set()
    for tag in soup.select(selector):
        if tag.find_parent(_NON_ARTICLE_REGIONS):
            continue
        published = _parse_publication_date(tag.get("content") or tag.get_text(strip=True))
        if published is not None:
            dates.add(published)
    return next(iter(dates)) if len(dates) == 1 else None


def extract_publication_date(html: str | bytes, url: str) -> datetime | None:
    soup = BeautifulSoup(html, "html.parser")
    meta_dates = [
        published
        for node in soup.select(_PUBLICATION_META)
        if node.find_parent("head") or node.parent is soup
        if (published := _parse_publication_date(node.get("content"))) is not None
    ]
    if meta_dates:
        return min(meta_dates)

    if urlsplit(url).hostname in {"www.jiemian.com", "jiemian.com"}:
        for node in soup.select(".article-view .article-info .info-s span"):
            published = _parse_publication_date(node.get_text(strip=True).replace("/", "-"))
            if published is not None:
                return published

    dates = _structured_publication_dates(soup, url)
    articles = soup.find_all("article", limit=2)
    if len(articles) == 1:
        article = articles[0]
        for node in article.select(_ARTICLE_PUBLICATION):
            if node.find_parent(("footer", "nav")):
                continue
            aside = node.find_parent("aside")
            if aside is not None:
                header = aside.find_parent("header")
                if not (header and (header is article or article in header.parents)):
                    continue
            value = node.get("datetime") or node.get("content") or node.get_text(strip=True)
            published = _parse_publication_date(value)
            if published is not None:
                dates.add(published)
    # Related articles can carry their own dates. Require an unambiguous date.
    if dates:
        return next(iter(dates)) if len(dates) == 1 else None
    return _publisher_publication_date(soup, url)


def fetch_publication_date(url: str) -> datetime | None:
    try:
        response = safe_http.safe_get(url, timeout=6, headers=_ARTICLE_FETCH_HEADERS)
    except (OSError, ValueError):
        return None
    if response.status_code != 200:
        return None
    raw_content = getattr(response, "content", None)
    html = raw_content if isinstance(raw_content, (bytes, bytearray)) else response.text
    return extract_publication_date(html, response.url)
