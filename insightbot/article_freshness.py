"""Read original publication dates from article pages."""

import json
from datetime import datetime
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


def _parse_publication_date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        published = datetime.fromisoformat(value)
    except ValueError:
        return None
    # A date without a time is only as fresh as the start of that day.
    return published if published.tzinfo else published.replace(tzinfo=_BRIEF_TIMEZONE)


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


def extract_publication_date(html: str, url: str) -> datetime | None:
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
        for node in articles[0].select(_ARTICLE_PUBLICATION):
            if node.find_parent(_NON_ARTICLE_REGIONS):
                continue
            value = node.get("datetime") or node.get("content") or node.get_text(strip=True)
            published = _parse_publication_date(value)
            if published is not None:
                dates.add(published)
    # Related articles can carry their own dates. Require an unambiguous date.
    return next(iter(dates)) if len(dates) == 1 else None


def fetch_publication_date(url: str) -> datetime | None:
    try:
        response = safe_http.safe_get(url, timeout=6)
    except (OSError, ValueError):
        return None
    if response.status_code != 200:
        return None
    return extract_publication_date(response.text, response.url)
