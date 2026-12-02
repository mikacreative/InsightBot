"""
test_editorial_pipeline.py — insightbot.editorial_pipeline 核心逻辑测试

测试范围：
  - Stage 1: build_global_candidates — 全量源汇总、链接去重
  - Stage 2: screen_global_candidates — 3x倍率、全量 vs 分片模式
  - Stage 3: assign_candidates_to_categories — 单归属、空板块允许
  - Stage 4: select_for_category — AI 终筛并生成最终标题/摘要
  - run_editorial_pipeline — 完整流水线编排、灰度开关
"""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from insightbot.article_freshness import (
    extract_publication_date,
    extract_rss_publication_date,
    fetch_publication_date,
    parse_rss_date,
)
from insightbot.editorial_pipeline import (
    _build_publication_scope_summary,
    _call_global_screen_once,
    _resolve_category_name,
    _normalize_search_result,
    _normalize_global_items,
    _parse_assignment_lines,
    _parse_assignment_response,
    _parse_final_edit_lines,
    _parse_global_screen_response,
    _parse_summary_lines,
    _remove_cross_category_duplicates,
    _validate_global_screen,
    assign_candidates_to_categories,
    build_global_candidates,
    run_editorial_pipeline,
    screen_global_candidates,
    search_global_candidates,
    select_for_category,
)


# ---------- Fixtures ----------

def _make_entry(title: str, link: str, hours_ago: float = 1.0, author: str = "Test Author"):
    entry = MagicMock()
    entry.title = title
    entry.link = link
    entry.summary = f"{title} 的摘要信息"
    entry.get = lambda key, default="": entry.summary if key == "summary" else default
    pub_time = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    entry.published_parsed = pub_time.timetuple()
    entry.published = pub_time.isoformat()
    entry.author_detail = {"name": author}
    return entry


def _make_feed(entries: list) -> MagicMock:
    feed = MagicMock()
    feed.entries = entries
    return feed


def _editorial_config():
    return {
        "ai": {
            "system_prompt": "全局系统提示词",
            "api_url": "https://api.test.com/v1/chat/completions",
            "api_key": "test-key",
            "model": "test-model",
            "editorial_pipeline": {
                "enabled": True,
                "global_shortlist_multiplier": 3,
                "allow_multi_assign": False,
                "inject_publication_scope_into_global": True,
                "assignment_batch_size": 20,
                "selection": {
                    "max_selected_items": 10,
                    "title_max_len": 50,
                    "summary_max_len": 60,
                    "full_context_threshold_chars": 20000,
                    "batch_size": 20,
                },
            },
        },
        "sources": {
            "rss": [
                {
                    "id": "marketing_feed",
                    "url": "https://example-marketing.com/feed.xml",
                    "enabled": True,
                    "tags": ["marketing"],
                    "section_hints": ["💡 营销行业"],
                },
                {
                    "id": "ai_feed",
                    "url": "https://example-ai.com/feed.xml",
                    "enabled": True,
                    "tags": ["ai"],
                    "section_hints": ["🤖 数智前沿"],
                },
            ],
            "search": {"enabled": False, "queries": []},
        },
        "sections": {
            "💡 营销行业": {
                "keywords": [],
                "source_hints": ["marketing"],
                "prompt": "只保留与数字营销直接相关的内容。",
            },
            "🤖 数智前沿": {
                "keywords": ["AI营销", "智能广告"],
                "source_hints": ["ai"],
                "prompt": "只保留AI工具的实际应用案例。",
            },
        },
    }


# ---------- Stage 1: build_global_candidates ----------


class TestBuildGlobalCandidates:
    """测试全局候选池构建：RSS抓取 + 24h时效过滤 + 链接去重"""

    @pytest.fixture(autouse=True)
    def article_date(self):
        with patch("insightbot.editorial_pipeline.fetch_publication_date") as fetch:
            fetch.return_value = datetime.now(timezone.utc) - timedelta(hours=1)
            yield fetch

    def test_aggregates_all_feed_sources(self, silent_logger):
        """所有板块的RSS源都应该被汇总到统一候选池"""
        entry1 = _make_entry("营销文章", "https://example.com/marketing-1", hours_ago=1)
        entry2 = _make_entry("AI工具文章", "https://example.com/ai-1", hours_ago=1)

        def mock_parse(url):
            if "marketing" in url:
                return _make_feed([entry1])
            return _make_feed([entry2])

        config = _editorial_config()
        with patch("insightbot.editorial_pipeline._parse_feed_url", side_effect=mock_parse):
            candidates = build_global_candidates(config=config, logger=silent_logger)

        links = [c["link"] for c in candidates]
        assert "https://example.com/marketing-1" in links
        assert "https://example.com/ai-1" in links
        assert len(candidates) == 2

    def test_recent_entries_are_included(self, silent_logger):
        """24小时以内的条目应该被包含"""
        entry = _make_entry("近期文章", "https://example.com/recent", hours_ago=2)
        with patch("insightbot.editorial_pipeline._parse_feed_url", return_value=_make_feed([entry])):
            candidates = build_global_candidates(
                config=_editorial_config(), logger=silent_logger
            )
        links = [c["link"] for c in candidates]
        assert "https://example.com/recent" in links

    def test_stale_entries_are_excluded(self, silent_logger, article_date):
        """超过24小时的条目应该被过滤"""
        entry = _make_entry("过期文章", "https://example.com/stale", hours_ago=30)
        article_date.return_value = datetime.now(timezone.utc) - timedelta(hours=30)
        with patch("insightbot.editorial_pipeline._parse_feed_url", return_value=_make_feed([entry])):
            candidates = build_global_candidates(
                config=_editorial_config(), logger=silent_logger
            )
        assert candidates == []

    def test_duplicate_links_are_deduplicated(self, silent_logger):
        """相同链接只保留一条"""
        entries = [
            _make_entry("原文标题", "https://example.com/dup", hours_ago=1),
            _make_entry("转载标题", "https://example.com/dup", hours_ago=1),
        ]
        with patch("insightbot.editorial_pipeline._parse_feed_url", return_value=_make_feed(entries)):
            candidates = build_global_candidates(
                config=_editorial_config(), logger=silent_logger
            )
        links = [c["link"] for c in candidates]
        assert links.count("https://example.com/dup") == 1
        assert len(links) == 1

    def test_returns_empty_list_when_all_feeds_fail(self, silent_logger):
        """所有RSS源都失败时返回空列表，不崩溃"""
        config = _editorial_config()
        with patch(
            "insightbot.editorial_pipeline._parse_feed_url",
            side_effect=Exception("Connection refused"),
        ):
            candidates = build_global_candidates(config=config, logger=silent_logger)
        assert candidates == []


class TestSearchCandidateNormalization:

    def test_drops_sogou_search_landing_pages(self):
        result = _normalize_search_result(
            {
                "title": "新智元 TTS 也要真人感",
                "link": "http://weixin.sogou.com/weixin?type=2&query=%E6%96%B0%E6%99%BA%E5%85%83",
                "snippet": "摘要",
                "source": "baidu",
            },
            section_hints=["🤖 数智前沿"],
        )
        assert result is None

    def test_normalizes_safe_search_result_urls(self):
        result = _normalize_search_result(
            {
                "title": "OpenAI 发布音频模型",
                "link": "https://example.com/a(b)?q=hello world",
                "snippet": "摘要",
                "source": "baidu",
            },
            section_hints=["🤖 数智前沿"],
        )
        assert result is not None
        assert result["link"] == "https://example.com/a%28b%29?q=hello+world"

    def test_strips_utm_tracking_params_while_preserving_functional_query(self):
        result = _normalize_search_result(
            {
                "title": "Digiday 行业报道",
                "link": "https://digiday.com/media/post/?id=42&utm_campaign=digidaydis&utm_medium=rss&utm_source=general-rss",
                "snippet": "摘要",
                "source": "baidu",
            },
            section_hints=["🤖 数智前沿"],
        )
        assert result is not None
        assert result["link"] == "https://digiday.com/media/post/?id=42"


@pytest.mark.parametrize("second_blocked", [True, False])
def test_baidu_distinguishes_security_page_from_empty_search(
    second_blocked, silent_logger, caplog
):
    challenge = '<meta charset="utf-8"><title>百度安全验证</title>'.encode("utf-8")
    empty = b'<title>Baidu Search</title><div id="content_left"></div>'

    def response(url, content):
        return SimpleNamespace(
            url=url, content=content, text=content.decode("iso-8859-1"),
            raise_for_status=lambda: None,
        )

    config = _editorial_config()
    config["sources"]["search"] = {
        "enabled": True, "provider": "baidu",
        "queries": [{"keywords": "广告公司 公关公司 营销 案例"}, {"keywords": "AI 数字营销"}],
    }
    with patch("insightbot.editorial_pipeline.requests.get", side_effect=[
        response("https://bioc-static.cdn.bcebos.com/pages/ds_svcp.html", b"<title>Check</title>"),
        response("https://www.baidu.com/s", challenge if second_blocked else empty),
    ]):
        assert search_global_candidates(config=config, logger=silent_logger) == []

    assert "关键词「广告公司 公关公司 营销 案例」→ 受阻" in caplog.text
    assert ("关键词「AI 数字营销」→ 受阻" in caplog.text) is second_blocked
    assert ("关键词「AI 数字营销」→ 0 条" in caplog.text) is not second_blocked
    assert ("搜索补充：0 条" in caplog.text) is not second_blocked
    assert f"百度搜索受阻：{2 if second_blocked else 1} 个 query" in caplog.text


@pytest.mark.parametrize("related_markup", [
    '<aside><meta name="pubdate" content="2026-11-29T09:00:00+08:00"></aside>',
    '<script type="application/ld+json">{"@type":"NewsArticle",'
    '"url":"/article?id=2","datePublished":"2026-11-29T09:00:00+08:00"}</script>',
])
def test_does_not_use_related_article_publication_date(related_markup):
    assert extract_publication_date(related_markup, "https://example.com/article?id=1") is None


def test_uses_structured_date_for_canonical_article():
    html = """
    <head>
      <link rel="canonical" href="/article?id=1">
      <script type="application/ld+json">
        {"@graph":[
          {"@type":"NewsArticle","url":"/article?id=2","datePublished":"2026-11-28T16:00:00Z"},
          {"@type":"NewsArticle","mainEntityOfPage":{"@id":"/article?id=1#article"},
           "datePublished":"2026-11-29T00:00:00Z"}
        ]}
      </script>
    </head>
    """
    assert extract_publication_date(
        html, "https://example.com/article?id=1&utm_source=baidu"
    ) == datetime.fromisoformat("2026-11-29T00:00:00+00:00")


def _woshipm_article_html(published: str, *, byline_date: str | None = None) -> str:
    return f"""
    <head><script type="application/ld+json">
    {{
        "@context": "https://schema.org",
        "@type": "Article",
        "name": "An article with "unescaped quotes"",
        "datePublished": "{published}",
        "commentCount": 0,
        "interactionStatistic": {{"@type": "InteractionCounter"}}
    }}
    </script></head>
    <div class="article--wrapper">
      <div class="artilce--meta2"><div class="meta--sup">
        <time>{byline_date or published[:10]}</time>
      </div></div>
    </div>
    """


@pytest.mark.parametrize(("url", "html"), [
    ("https://www.gov.cn/zhengce/202611/content_7087544.htm",
     '<head><meta name="lastmodifiedtime" content="2026-11-29-13:18:00"></head>'),
    ("https://example.com/zhengce/202611/content_7087544.htm",
     '<head><meta name="firstpublishedtime" content="2026-11-29-13:18:00"></head>'),
    ("https://www.chinanews.com.cn/index.html",
     '<div id="BaiduSpider"><span id="pubtime_baidu">2026-11-29 21:52:13</span></div>'),
    ("https://www.meihua.info/shots/7108364353553408",
     '<aside><div class="shots-info-content"><div class="title-group"><div class="info">'
     '<span class="info-item"><span>2026-11-29</span></span></div></div></div></aside>'),
    ("https://www.meihua.info/article/7104823688496128",
     '<aside><article class="article-detail"><header><div class="subinfo"><span class="info">'
     '<span class="info-item"><span>2026-11-23</span></span></span></div></header>'
     '</article></aside>'),
    ("https://www.woshipm.com/ai/6502309.html",
     _woshipm_article_html("2026-11-27T17:11:20", byline_date="2026-11-29")),
])
def test_publisher_date_fallback_requires_primary_article_evidence(url, html):
    assert extract_publication_date(html, url) is None


def test_extracts_meihua_article_publication_date():
    html = (
        '<article class="article-detail"><header><div class="subinfo">'
        '<span class="info"><span class="info-item"><span>2026-11-23</span></span></span>'
        '</div></header></article>'
    )
    assert extract_publication_date(
        html, "https://www.meihua.info/article/7104823688496128"
    ) == datetime.fromisoformat("2026-11-23T00:00:00+08:00")


def test_fetch_publication_date_sends_browser_headers_and_parses_raw_bytes():
    raw_html = (
        '<meta charset="utf-8">'
        '<meta property="article:published_time" content="2026-11-29T09:30:00+08:00">'
        '<title>中文标题</title>'
    ).encode("utf-8")
    response = SimpleNamespace(
        status_code=200,
        url="https://example.com/post",
        content=raw_html,
        text="garbled-iso-8859-1",
    )
    with patch("insightbot.safe_http.safe_get", return_value=response) as get_article:
        published = fetch_publication_date("https://example.com/post")

    assert published == datetime.fromisoformat("2026-11-29T09:30:00+08:00")
    headers = get_article.call_args.kwargs["headers"]
    assert "Mozilla/5.0" in headers["User-Agent"]


def test_daily_brief_replays_all_missed_publisher_dates(silent_logger, caplog):
    fixture_path = Path(__file__).with_name("fixtures") / "publication_date_replay_2026-11-29.json"
    replay = json.loads(fixture_path.read_text(encoding="utf-8"))
    as_of = datetime.fromisoformat(replay["window_end"])
    templates = {
        "chinanews": '<div id="BaiduSpider"><span id="pubtime_baidu">{}</span></div>',
        "gov": '<head><meta name="firstpublishedtime" content="{}"></head>',
        "meihua": '<div class="shots-info-content"><div class="title-group"><div class="info">'
                  '<span class="info-item"><span>{}</span></span></div></div></div>',
    }
    formats = {
        "chinanews": "%Y-%m-%d %H:%M:%S",
        "gov": "%Y-%m-%d-%H:%M:%S",
        "meihua": "%Y-%m-%d",
        "woshipm": "%Y-%m-%dT%H:%M:%S",
    }
    articles = {}
    eligible = {}
    for publisher, pages in replay["pages"].items():
        for url, date in pages.items():
            if publisher == "woshipm":
                articles[url] = _woshipm_article_html(date)
            else:
                articles[url] = templates[publisher].format(date)
            published = datetime.strptime(date, formats[publisher]).replace(tzinfo=as_of.tzinfo)
            if as_of - timedelta(hours=24) <= published <= as_of:
                eligible[url] = published
    assert len(articles) == 79 and len(eligible) == 42
    articles.update({
        "https://www.jiemian.com/article/12185993.html":
            '<div class="article-view"><div class="article-info"><p class="info-s">'
            '<span>2024/12/30 12:30</span></p></div></div>',
        "https://news.sina.cn/sx/2024-01-22/detail-inaekwyw4984114.d.html":
            '<head><meta property="article:published_time" content="2024-01-22 16:51:00"></head>',
    })

    def article_response(url, **_kwargs):
        return SimpleNamespace(status_code=200, url=url, text=articles[url])

    config = _editorial_config()
    config["sources"]["rss"] = [{"id": "replay", "url": "https://example.com/replay.xml"}]
    with (
        patch("insightbot.editorial_pipeline.datetime", wraps=datetime) as clock,
        patch("insightbot.editorial_pipeline._parse_feed_url",
              return_value=_make_feed([_make_entry(url, url) for url in articles])),
        patch("insightbot.safe_http.safe_get", side_effect=article_response),
    ):
        clock.now.return_value = as_of
        candidates = build_global_candidates(config=config, logger=silent_logger)

    assert {c["link"]: datetime.fromisoformat(c["published_at"]) for c in candidates} == eligible
    assert "超出24小时 39" in caplog.text
    assert "发布日期无法核实 0" in caplog.text


def test_daily_brief_checks_original_publication_times(silent_logger, caplog):
    as_of = datetime.fromisoformat("2026-11-29T10:00:00+08:00")
    jiemian_redirect = (
        "http://www.baidu.com/link?url=iWvknhL_NxPKH1J20s43ZlcGwdSu6r7Zfrugky6e4HaU"
        "-0udtXrWWa0eYVJAujoFSyli_5THfsxM4rPD8qOEEa"
    )
    sina_redirect = (
        "http://www.baidu.com/link?url=M5gszO4EPk2siWRZTbvw7vKCnubZCSpQWZspk34yJT932Y_pdjZHjFNet"
        "6j2YLglqZoUFMgp7imunegZ8R6ECZ4xvgnSGyj8yNI61Vb9I1Jf95fdzMxUbsLRmRyTDXFf"
    )
    jiemian = "https://www.jiemian.com/article/12185993.html"
    sina = "https://news.sina.cn/sx/2024-01-22/detail-inaekwyw4984114.d.html"
    fresh = "https://example.com/exactly-24-hours"
    modified_only = "https://example.com/2026-11-29/undated"
    future = "https://example.com/future"
    older = "https://example.com/just-too-old"
    fresh_search = "https://example.com/fresh-search"
    fresh_without_rss_date = "https://example.com/fresh-without-rss-date"
    inaccessible = "https://example.com/unavailable"
    pages = {
        jiemian_redirect: (jiemian,
            '<div class="article-view"><div class="article-info"><p class="info-s">'
            '<span>2024/12/30 12:30</span></p></div></div>'),
        sina_redirect: (sina,
            '<meta property="article:published_time" content="2024-01-22 16:51:00">'),
        fresh: (fresh,
            '<script type="application/ld+json">{"@type":"NewsArticle",'
            '"datePublished":"2026-11-28T02:00:00Z"}</script>'),
        modified_only: (modified_only,
            '<meta property="article:modified_time" content="2026-11-29T09:00:00+08:00">'
            '<article><time>2026-11-29 09:00</time><aside>'
            '<time itemprop="datePublished" datetime="2026-11-29T09:00:00+08:00"></time>'
            '</aside></article>'),
        future: (future,
            '<article><time itemprop="datePublished" '
            'datetime="2026-11-29T10:01:00+08:00"></time></article>'),
        older: (older,
            '<meta property="article:published_time" content="2026-11-28T09:59:59+08:00">'),
        fresh_search: (fresh_search,
            '<meta property="og:published_time" content="2026-11-29T00:00:00Z">'),
        fresh_without_rss_date: (fresh_without_rss_date,
            '<article><time itemprop="datePublished" '
            'datetime="2026-11-29T09:30:00+08:00"></time></article>'),
    }

    def article_response(url, **_kwargs):
        if url == inaccessible:
            return SimpleNamespace(status_code=403, url=url, text="")
        original_url, html = pages[url]
        return SimpleNamespace(status_code=200, url=original_url, text=html)

    recent_rss = _make_entry("RSS entry without pubDate", fresh_without_rss_date)
    del recent_rss.published_parsed
    del recent_rss.published
    rss_entries = [
        _make_entry("Right at the 24h cutoff", fresh),
        _make_entry("Old original with a fresh RSS timestamp", sina_redirect),
        _make_entry("Only modified time is known", modified_only),
        _make_entry("Future publication time", future),
        _make_entry("One second older than 24 hours", older),
        _make_entry("Original page unavailable", inaccessible),
        recent_rss,
    ]
    baidu_results = [
        {"title": "十位广告大咖心中的年度最佳案例", "link": jiemian_redirect, "source": "baidu"},
        {"title": "李燕：AIGC重塑企业数字营销战略", "link": sina_redirect, "source": "baidu"},
        {"title": "Only modified time is known", "link": modified_only, "source": "baidu"},
        {"title": "Fresh article from Baidu", "link": fresh_search, "source": "baidu"},
    ]
    config = _editorial_config()
    config["sources"]["search"] = {
        "enabled": True, "provider": "baidu", "queries": [{"keywords": "营销"}],
    }
    with (
        patch("insightbot.editorial_pipeline.datetime", wraps=datetime) as clock,
        patch("insightbot.editorial_pipeline._parse_feed_url", return_value=_make_feed(rss_entries)),
        patch("insightbot.editorial_pipeline._search_baidu", return_value=baidu_results),
        patch("insightbot.safe_http.safe_get", side_effect=article_response) as get_article,
    ):
        clock.now.side_effect = lambda tz=None: (
            as_of.astimezone(tz) if tz else as_of.replace(tzinfo=None)
        )
        candidates = build_global_candidates(config=config, logger=silent_logger)

    assert [c["link"] for c in candidates] == [fresh, fresh_without_rss_date, fresh_search]
    assert datetime.fromisoformat(candidates[0]["published_at"]) == datetime.fromisoformat(
        "2026-11-28T02:00:00+00:00"
    )
    assert {call.args[0] for call in get_article.call_args_list} == {*pages, inaccessible}
    assert get_article.call_count == len(pages) + 1
    assert "超出24小时 3" in caplog.text
    assert "发布日期在未来 1" in caplog.text
    assert "发布日期无法核实 2" in caplog.text
    assert "发布日期无法核实域名分布（前10）：example.com:2" in caplog.text


def test_extracts_199it_date_inside_article_header_aside():
    positive = (
        '<article><header><aside class="entry-meta">'
        '<time class="entry-date" datetime="2026-11-29T19:02:29+08:00" itemprop="datePublished">'
        '2026年11月29日</time></aside></header></article>'
    )
    negative = (
        '<aside><header>'
        '<time class="entry-date" datetime="2026-11-29T19:02:29+08:00" itemprop="datePublished">'
        '2026年11月29日</time></header></aside>'
    )
    assert extract_publication_date(
        positive, "http://www.199it.com/archives/1866499.html"
    ) == datetime.fromisoformat("2026-11-29T19:02:29+08:00")
    assert extract_publication_date(
        negative, "http://www.199it.com/archives/1866499.html"
    ) is None


def test_parse_rss_publication_date_formats():
    assert parse_rss_date("2026-11-29 16:13:37  +0800") == datetime.fromisoformat(
        "2026-11-29T16:13:37+08:00"
    )
    assert parse_rss_date("Sun, 29 Nov 2026 12:00:00 +0800") == datetime.fromisoformat(
        "2026-11-29T12:00:00+08:00"
    )
    assert parse_rss_date("Sun, 29 Nov 2026 11:02:29 +0000") == datetime.fromisoformat(
        "2026-11-29T11:02:29+00:00"
    )
    assert parse_rss_date("Fri, 27 Nov 2026 08:51:42 GMT") == datetime.fromisoformat(
        "2026-11-27T08:51:42+00:00"
    )
    assert parse_rss_date("Sun, 29 Nov 2026 04:00:00 -0000") == datetime(
        2026, 11, 29, 4, 0, 0, tzinfo=timezone.utc
    )

    entry = SimpleNamespace(
        published="",
        published_parsed=time.strptime("2026-11-29 11:02:29", "%Y-%m-%d %H:%M:%S"),
    )
    assert extract_rss_publication_date(entry) == datetime(2026, 11, 29, 11, 2, 29, tzinfo=timezone.utc)


def test_tiered_rss_freshness_policy(silent_logger, caplog):
    as_of = datetime.fromisoformat("2026-11-30T00:30:00+08:00")

    old_rss_url = "https://example.com/old-rss"
    weixin_url = "https://mp.weixin.qq.com/s?__biz=abc&mid=1"
    kr_url = "https://36kr.com/p/4090559552748169?f=rss"
    meihua_url = "https://www.meihua.info/article/7110900232225792"
    overridden_url = "https://news.sina.cn/sx/2024-01-22/detail-inaekwyw4984114.d.html"
    sogou_url = "http://weixin.sogou.com/weixin?type=2&query=test"
    search_unverified_url = "https://example.com/search-403"

    def _rss_entry(title: str, link: str, published: str):
        e = SimpleNamespace(
            title=title,
            link=link,
            summary=f"{title} 摘要",
            published=published,
            author_detail={"name": "Feed"},
        )
        return e

    rss_entries = [
        _rss_entry("Old RSS entry", old_rss_url, "Sat, 28 Nov 2026 23:00:00 +0800"),
        _rss_entry("WeChat captcha", weixin_url, "Sun, 29 Nov 2026 12:00:00 +0800"),
        _rss_entry("36kr WAF", kr_url, "2026-11-29 16:13:37  +0800"),
        _rss_entry("Meihua relative time", meihua_url, "Sun, 29 Nov 2026 08:51:42 GMT"),
        _rss_entry("Old article disguised as fresh RSS", overridden_url, "Sun, 29 Nov 2026 20:00:00 +0800"),
        _rss_entry("Sogou landing link", sogou_url, "Sun, 29 Nov 2026 20:00:00 +0800"),
    ]
    baidu_results = [
        {"title": "Unverified search item", "link": search_unverified_url, "source": "baidu"},
    ]
    pages = {
        weixin_url: '<title></title><div>wappoc_appmsgcaptcha</div>',
        kr_url: '<html><body><script>/* waf */</script></body></html>',
        meihua_url: (
            '<article class="article-detail"><header><div class="subinfo">'
            '<span class="info"><span class="info-item"><span>2天前</span></span></span>'
            '</div></header></article>'
        ),
        overridden_url: '<meta property="article:published_time" content="2024-01-22 16:51:00">',
    }

    def article_response(url, **_kwargs):
        if url == search_unverified_url:
            return SimpleNamespace(status_code=403, url=url, content=b"", text="")
        html = pages[url]
        return SimpleNamespace(status_code=200, url=url, content=html.encode("utf-8"), text=html)

    config = _editorial_config()
    config["sources"]["search"] = {
        "enabled": True, "provider": "baidu", "queries": [{"keywords": "营销"}],
    }

    with (
        patch("insightbot.editorial_pipeline.datetime", wraps=datetime) as clock,
        patch("insightbot.editorial_pipeline._parse_feed_url", return_value=_make_feed(rss_entries)),
        patch("insightbot.editorial_pipeline._search_baidu", return_value=baidu_results),
        patch("insightbot.safe_http.safe_get", side_effect=article_response) as get_article,
    ):
        clock.now.side_effect = lambda tz=None: (
            as_of.astimezone(tz) if tz else as_of.replace(tzinfo=None)
        )
        candidates = build_global_candidates(config=config, logger=silent_logger)

    assert [c["link"] for c in candidates] == [weixin_url, kr_url, meihua_url]
    assert all("rss_published_at" not in c for c in candidates)
    assert datetime.fromisoformat(candidates[0]["published_at"]) == datetime.fromisoformat(
        "2026-11-29T12:00:00+08:00"
    )
    assert datetime.fromisoformat(candidates[1]["published_at"]) == datetime.fromisoformat(
        "2026-11-29T16:13:37+08:00"
    )
    assert datetime.fromisoformat(candidates[2]["published_at"]) == datetime.fromisoformat(
        "2026-11-29T08:51:42+00:00"
    )

    fetched_urls = {call.args[0] for call in get_article.call_args_list}
    assert old_rss_url not in fetched_urls
    assert sogou_url not in fetched_urls
    assert fetched_urls == {weixin_url, kr_url, meihua_url, overridden_url, search_unverified_url}

    assert "已跳过非原文搜索落地页链接 2 条" in caplog.text
    assert "通过 3（原文核实 0，回退RSS 3）" in caplog.text
    assert "超出24小时 2（RSS预剪枝 1，原文推翻RSS 1）" in caplog.text
    assert "发布日期无法核实 1" in caplog.text
    assert "回退RSS日期域名分布（前10）：" in caplog.text
    assert "发布日期无法核实域名分布（前10）：example.com:1" in caplog.text


# ---------- Stage 2: screen_global_candidates ----------


class TestScreenGlobalCandidates:
    """测试全局初筛：3x倍率、全量 vs 分片模式"""

    def test_returns_empty_when_candidates_empty(self, silent_logger):
        """空候选池直接返回空结果"""
        result = screen_global_candidates(config=_editorial_config(), candidates=[], logger=silent_logger)
        assert result["ok"] is True
        assert result["screened"] == []
        assert result["selection_mode"] == "empty"

    def test_shortlist_respects_3x_multiplier(self, silent_logger):
        """初筛结果数量应该接近 3x 目标数量"""
        candidates = [
            {"title": f"新闻{i}", "link": f"https://example.com/news{i}", "summary": "摘要"}
            for i in range(30)
        ]
        ai_response = json.dumps({
            "items": [
                {
                    "title": f"筛选{i}",
                    "link": f"https://example.com/selected{i}",
                    "summary": "摘要",
                    "priority_score": 0.8,
                    "editorial_note": "理由",
                }
                for i in range(10)
            ]
        }, ensure_ascii=False)

        with patch("insightbot.editorial_pipeline._call_global_screen_once", return_value={
            "ok": True,
            "record": {"status": "success"},
            "items": json.loads(ai_response)["items"],
            "error": None,
        }):
            result = screen_global_candidates(config=_editorial_config(), candidates=candidates, logger=silent_logger)

        assert result["ok"] is True
        assert len(result["screened"]) == 10
        assert result["selection_mode"] == "full"

    def test_uses_chunked_mode_when_over_threshold(self, silent_logger):
        """输入超过阈值时应该走分片模式"""
        # 制造大量候选，让输入文本超过阈值
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["full_context_threshold_chars"] = 100
        config["ai"]["editorial_pipeline"]["selection"]["batch_size"] = 5

        candidates = [
            {
                "title": f"新闻{i}",
                "link": f"https://example.com/news{i}",
                "summary": "这是一段足够长的摘要，用来触发分片模式使输入超过阈值。",
            }
            for i in range(20)
        ]

        def mock_chunk_call(**kwargs):
            return {
                "ok": True,
                "record": {"stage": "global_chunk", "status": "success"},
                "items": [
                    {
                        "title": f"选中{i}",
                        "link": f"https://example.com/selected{i}",
                        "summary": "摘要",
                        "priority_score": 0.8,
                        "editorial_note": "理由",
                    }
                    for i in range(3)
                ],
                "error": None,
            }

        with patch("insightbot.editorial_pipeline._call_global_screen_once", side_effect=mock_chunk_call):
            with patch("insightbot.editorial_pipeline.time.sleep"):
                result = screen_global_candidates(config=config, candidates=candidates, logger=silent_logger)

        assert result["ok"] is True
        assert result["selection_mode"] == "chunked"

    def test_injects_publication_scope_when_enabled(self, silent_logger):
        """当 inject_publication_scope_into_global=True 时应该注入刊物定位"""
        config = _editorial_config()
        candidates = [{"title": "新闻", "link": "https://example.com/1", "summary": "摘要"}]

        captured_prompts = []

        def mock_call(**kwargs):
            captured_prompts.append(kwargs["system_prompt"])
            return {
                "ok": True,
                "record": {"status": "success"},
                "items": [],
                "error": None,
            }

        with patch("insightbot.editorial_pipeline._call_global_screen_once", side_effect=mock_call):
            screen_global_candidates(config=config, candidates=candidates, logger=silent_logger)

        assert len(captured_prompts) == 1
        assert "💡 营销行业" in captured_prompts[0]
        assert "🤖 数智前沿" in captured_prompts[0]


class TestValidateGlobalScreen:
    """测试全局初筛 AI 返回解析"""

    def test_parses_valid_json_with_priority_score(self):
        raw = json.dumps({
            "items": [
                {
                    "title": "测试标题",
                    "link": "https://example.com/1",
                    "summary": "测试摘要",
                    "priority_score": 0.9,
                    "editorial_note": "很有价值",
                }
            ]
        }, ensure_ascii=False)
        settings = {
            "max_selected_items": 10,
            "title_max_len": 50,
            "summary_max_len": 60,
        }
        items = _validate_global_screen(raw, selection_settings=settings)
        assert len(items) == 1
        assert items[0]["priority_score"] == 0.9
        assert items[0]["editorial_note"] == "很有价值"

    def test_filters_empty_urls(self):
        """空URL应该被过滤"""
        raw = json.dumps({
            "items": [
                {"title": "标题", "link": "", "summary": "摘要"}
            ]
        }, ensure_ascii=False)
        items = _validate_global_screen(raw, selection_settings={
            "max_selected_items": 10, "title_max_len": 50, "summary_max_len": 60
        })
        assert items == []

    def test_returns_empty_for_invalid_json(self):
        items = _validate_global_screen("not json", selection_settings={
            "max_selected_items": 10, "title_max_len": 50, "summary_max_len": 60
        })
        assert items == []

    def test_extracts_json_from_surrounding_text(self):
        raw = '结果如下：{"items":[{"title":"标题","link":"https://example.com/1","summary":"摘要","priority_score":0.8}]}'
        items = _validate_global_screen(raw, selection_settings={
            "max_selected_items": 10, "title_max_len": 50, "summary_max_len": 60
        })
        assert len(items) == 1
        assert items[0]["link"] == "https://example.com/1"

    def test_retries_invalid_text_before_returning_items(self):
        raw = "C001 | 0.80 | 理由"
        with patch("insightbot.editorial_pipeline.chat_completion", side_effect=["not json", raw]) as mock_ai:
            with patch("insightbot.editorial_pipeline.time.sleep"):
                result = _call_global_screen_once(
                    config=_editorial_config(),
                    news_list=[
                        {
                            "title": "新闻",
                            "link": "https://example.com/1",
                            "summary": "摘要",
                            "source_section_hints": ["💡 营销行业"],
                        }
                    ],
                    system_prompt="只输出行协议",
                    selection_settings={
                        "max_selected_items": 10,
                        "title_max_len": 50,
                        "summary_max_len": 60,
                    },
                    stage_label="global_full",
                    batch_no=1,
                )
        assert mock_ai.call_count == 2
        assert result["items"][0]["link"] == "https://example.com/1"
        assert result["items"][0]["title"] == "新闻"
        assert result["items"][0]["priority_score"] == 0.8

    def test_global_screen_filters_low_score_rejected_items(self):
        candidates = [
            {"title": "保留", "link": "https://example.com/keep", "summary": "摘要"},
            {"title": "排除", "link": "https://example.com/drop", "summary": "摘要"},
        ]
        result = _parse_global_screen_response(
            "C001 | 0.75 | 有价值\nC002 | 0.10 | 排除",
            candidates,
            selection_settings={
                "max_selected_items": 10,
                "title_max_len": 50,
                "summary_max_len": 60,
                "min_priority_score": 0.5,
            },
        )

        assert [item["link"] for item in result] == ["https://example.com/keep"]


class TestNormalizeGlobalItems:
    """测试全局初筛结果标准化"""

    def test_deduplicates_by_url(self):
        items = [
            {"title": "标题1", "link": "https://example.com/1", "summary": "摘要", "priority_score": 0.5},
            {"title": "标题2", "link": "https://example.com/1", "summary": "摘要2", "priority_score": 0.6},
        ]
        settings = {"title_max_len": 50, "summary_max_len": 60}
        result = _normalize_global_items(items, selection_settings=settings)
        assert len(result) == 1

    def test_preserves_priority_score_and_editorial_note(self):
        """优先级分数和编辑备注应该被保留"""
        items = [
            {
                "title": "标题",
                "link": "https://example.com/1",
                "summary": "摘要",
                "priority_score": 0.9,
                "editorial_note": "重要",
            }
        ]
        settings = {"title_max_len": 50, "summary_max_len": 60}
        result = _normalize_global_items(items, selection_settings=settings)
        assert len(result) == 1
        assert result[0]["priority_score"] == 0.9
        assert result[0]["editorial_note"] == "重要"


# ---------- Stage 3: assign_candidates_to_categories ----------


class TestAssignCandidatesToCategories:
    """测试板块分配：单归属、空板块允许"""

    def test_returns_empty_map_when_no_candidates(self, silent_logger):
        """无候选时返回空映射"""
        config = _editorial_config()
        result = assign_candidates_to_categories(
            config=config, screened_candidates=[], logger=silent_logger
        )
        assert result["ok"] is True
        assert result["category_candidate_map"] == {"💡 营销行业": [], "🤖 数智前沿": []}
        assert result["unassigned"] == []

    def test_single_assignment_per_candidate(self, silent_logger):
        """一条内容只应归属一个板块"""
        candidates = [
            {"title": "文章1", "link": "https://example.com/1", "summary": "摘要"},
        ]
        config = _editorial_config()

        # 直接 mock _assign_batch_once 返回值，验证单归属结构
        with patch("insightbot.editorial_pipeline._assign_batch_once", return_value={
            "assignments": {"💡 营销行业": candidates, "🤖 数智前沿": []},
            "unassigned": [],
            "record": {"status": "success"},
        }):
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        # 验证单归属：候选只出现在一个板块
        marketing_assigned = result["category_candidate_map"]["💡 营销行业"]
        ai_assigned = result["category_candidate_map"]["🤖 数智前沿"]
        assert len(marketing_assigned) == 1
        assert len(ai_assigned) == 0
        assert marketing_assigned[0]["link"] == "https://example.com/1"

    def test_unassigned_candidates_are_tracked(self, silent_logger):
        """无法分配到任何板块的候选应该被记录到 unassigned"""
        candidates = [
            {"title": "无关内容", "link": "https://example.com/irrelevant", "summary": "摘要"},
        ]
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline._assign_batch_once", return_value={
            "assignments": {"💡 营销行业": [], "🤖 数智前沿": []},
            "unassigned": candidates,
            "record": {"status": "success"},
        }):
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        assert len(result["unassigned"]) == 1
        assert result["unassigned"][0]["link"] == "https://example.com/irrelevant"

    def test_resolves_category_without_emoji(self):
        category_list = ["💡 营销行业", "🤖 数智前沿"]
        assert _resolve_category_name("营销行业", category_list) == "💡 营销行业"
        assert _resolve_category_name("数智前沿", category_list) == "🤖 数智前沿"

    def test_assign_batch_accepts_normalized_category_name(self, silent_logger):
        candidates = [
            {"title": "文章1", "link": "https://example.com/1", "summary": "摘要"},
        ]
        config = _editorial_config()

        raw_response = "C001 | 营销行业 | 匹配营销案例"

        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw_response):
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        assert len(result["category_candidate_map"]["💡 营销行业"]) == 1
        assert result["category_candidate_map"]["💡 营销行业"][0]["assignment_reason"] == "匹配营销案例"
        assert result["unassigned"] == []

    def test_assignment_uses_ai_before_source_section_hints(self, silent_logger):
        candidates = [
            {
                "title": "AI营销文章",
                "link": "https://example.com/ai",
                "summary": "摘要",
                "source_section_hints": ["🤖 数智前沿"],
            },
        ]
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.chat_completion", return_value="C001 | 营销行业 | AI判断为营销案例") as mock_ai:
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        mock_ai.assert_called_once()
        assert len(result["category_candidate_map"]["💡 营销行业"]) == 1
        assert result["category_candidate_map"]["💡 营销行业"][0]["assignment_reason"] == "AI判断为营销案例"

    def test_assignment_falls_back_to_source_section_hints_when_ai_empty(self, silent_logger):
        candidates = [
            {
                "title": "AI营销文章",
                "link": "https://example.com/ai",
                "summary": "摘要",
                "source_section_hints": ["🤖 数智前沿"],
            },
        ]
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.chat_completion", return_value="NONE"):
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        assert len(result["category_candidate_map"]["🤖 数智前沿"]) == 1
        assert result["category_candidate_map"]["🤖 数智前沿"][0]["assignment_reason"] == "source_hint_fallback"

    def test_policy_hint_requires_policy_evidence(self, silent_logger):
        candidates = [
            {
                "title": "China Robotaxi Firms Expand Fleet",
                "link": "https://example.com/robotaxi",
                "summary": "Robotaxi companies expand commercial operations.",
                "source_url": "https://www.chinanews.com.cn/cj/2026/05-29/example.shtml",
                "source_section_hints": ["📢 政策导向"],
            },
        ]
        config = _editorial_config()
        config["sections"]["📢 政策导向"] = {
            "keywords": [],
            "source_hints": ["policy"],
            "prompt": "政策导向",
        }

        with patch("insightbot.editorial_pipeline.chat_completion", return_value="NONE") as mock_ai:
            result = assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )

        mock_ai.assert_called_once()
        assert result["category_candidate_map"]["📢 政策导向"] == []
        assert result["unassigned"][0]["link"] == "https://example.com/robotaxi"

    def test_assignment_parser_extracts_json_from_surrounding_text(self):
        raw = '输出：{"assignments":[{"candidate_index":1,"assigned_category":"💡 营销行业","reason":"匹配"}]}'
        assignments = _parse_assignment_response(raw)
        assert assignments == [
            {"candidate_index": 1, "assigned_category": "💡 营销行业", "reason": "匹配"}
        ]

    def test_assignment_line_parser_extracts_minimal_contract(self):
        assignments = _parse_assignment_lines(
            "C001 | 营销行业 | 匹配\nC002 | 数智前沿 | AI应用",
            {"C001", "C002"},
            ["💡 营销行业", "🤖 数智前沿"],
        )
        assert assignments == [
            {"ref": "C001", "assigned_category": "💡 营销行业", "reason": "匹配"},
            {"ref": "C002", "assigned_category": "🤖 数智前沿", "reason": "AI应用"},
        ]


class TestBuildPublicationScopeSummary:
    """测试刊物整体栏目定位摘要构建"""

    def test_includes_all_category_prompts(self):
        config = _editorial_config()
        summary = _build_publication_scope_summary(config)
        assert "💡 营销行业" in summary
        assert "🤖 数智前沿" in summary
        assert "只保留与数字营销直接相关的内容" in summary
        assert "只保留AI工具的实际应用案例" in summary


# ---------- Stage 4: select_for_category ----------


class TestSelectForCategory:
    """测试板块最终输出：AI 终筛并生成最终标题/摘要，代码只校验与渲染"""

    def test_uses_ai_final_title_summary_and_code_owned_url(self, silent_logger):
        candidates = [
            {
                "title": "[RSS] 文章频道 - 原始长标题",
                "link": "https://example.com/1",
                "summary": "测试摘要",
                "priority_score": 0.8,
                "editorial_note": "理由",
                "image_url": "https://cdn.example.com/cover.jpg",
            }
        ]
        config = _editorial_config()
        raw = "C001 | KEEP | AI改写标题 | AI改写摘要，说明营销启示 | 适合发布"

        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw) as mock_ai:
            result = select_for_category(
                config=config,
                category_name="💡 营销行业",
                candidates=candidates,
                logger=silent_logger,
            )

        mock_ai.assert_called_once()
        assert mock_ai.call_args[1]["json_mode"] is False
        assert result["selection_mode"] == "ai_final_edit"
        assert result["status"] == "success"
        assert result["selected_items"] == [
            {
                "title": "AI改写标题",
                "url": "https://example.com/1",
                "summary": "AI改写摘要，说明营销启示",
                "image_url": "https://cdn.example.com/cover.jpg",
            }
        ]
        assert "### [AI改写标题](https://example.com/1)" in result["preview_markdown"]

    def test_does_not_backfill_when_ai_keeps_fewer_than_max(self, silent_logger):
        candidates = [
            {"title": f"候选{i}", "link": f"https://example.com/{i}", "summary": "摘要", "priority_score": 0.9 - i * 0.01}
            for i in range(1, 6)
        ]
        config = _editorial_config()
        raw = (
            "C001 | KEEP | 保留一 | 摘要一说明营销启示 | 合格\n"
            "C002 | KEEP | 保留二 | 摘要二说明营销启示 | 合格\n"
            "C003 | DROP | - | - | 边缘\n"
            "C004 | DROP | - | - | 边缘\n"
            "C005 | DROP | - | - | 边缘"
        )

        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw):
            result = select_for_category(
                config=config,
                category_name="💡 营销行业",
                candidates=candidates,
                logger=silent_logger,
            )

        assert result["status"] == "success"
        assert [item["title"] for item in result["selected_items"]] == ["保留一", "保留二"]

    def test_repairs_overlong_keep_even_with_valid_drop(self, silent_logger):
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["summary_max_len"] = 50
        candidates = [
            {"title": "弃用候选", "link": "https://example.com/drop"},
            {"title": "保留候选", "link": "https://example.com/keep"},
        ]
        long_summary = "甲" * 51
        raw = f"C001 | DROP | - | - | 相关性不足\nC002 | KEEP | 完整标题 | {long_summary} | 适合发布"
        with patch(
            "insightbot.editorial_pipeline.chat_completion",
            side_effect=[raw, "C002 | 改写后的摘要，说明具体影响"],
        ) as mock_ai:
            result = select_for_category(
                config=config,
                category_name="🤖 数智前沿",
                candidates=candidates,
                logger=silent_logger,
            )

        assert mock_ai.call_count == 2
        repair_input = mock_ai.call_args.kwargs["user_text"]
        assert "C002" in repair_input and long_summary in repair_input
        assert "C001" not in repair_input and "https://" not in repair_input
        assert result["selected_items"] == [{
            "title": "完整标题",
            "url": "https://example.com/keep",
            "summary": "改写后的摘要，说明具体影响",
            "image_url": "",
        }]

    def test_only_retries_the_summaries_still_invalid_after_rewrite(self, silent_logger):
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["summary_max_len"] = 50
        candidates = [
            {"title": f"候选{i}", "link": f"https://example.com/{i}", "priority_score": 1 / i}
            for i in range(1, 4)
        ]
        long_summary = "甲" * 51
        replies = [
            f"C001 | KEEP | 标题一 | {long_summary} | 合格\n"
            f"C002 | KEEP | 标题二 | {long_summary} | 合格\n"
            "C003 | DROP | - | - | 相关性不足",
            f"C001 | 第一条缩短后的摘要\nC002 | {long_summary}\nC003 | 未入选但伪造的摘要",
            "C002 | 第二条缩短后的摘要",
        ]
        with (
            patch("insightbot.editorial_pipeline.chat_completion", side_effect=replies) as mock_ai,
            patch("insightbot.editorial_pipeline.time.sleep"),
        ):
            result = select_for_category(
                config=config, category_name="🤖 数智前沿", candidates=candidates, logger=silent_logger
            )

        assert mock_ai.call_count == 3
        retry_input = mock_ai.call_args.kwargs["user_text"]
        assert "C002" in retry_input and "C001" not in retry_input and "C003" not in retry_input
        assert [item["summary"] for item in result["selected_items"]] == [
            "第一条缩短后的摘要", "第二条缩短后的摘要",
        ]

    @pytest.mark.parametrize(
        ("replies", "empty_reason"),
        [
            (["NONE"], "model_returned_none"),
            (["C001 | DROP | - | - | 无营销相关性"], "model_dropped_all"),
            ([TimeoutError("private response body")] * 3, "model_request_failed"),
            (["无法解析的自由文本"] * 3, "invalid_model_response"),
            (["C001 | KEEP | 完整标题 | " + "甲" * 51 + " | 合格",
              "C001 | " + "乙" * 51, "C001 | " + "乙" * 51, "C001 | " + "乙" * 51], "keep_rejected"),
        ],
    )
    def test_empty_final_reason_is_saved_in_task_history(self, tmp_path, monkeypatch, replies, empty_reason):
        from insightbot.run_history import get_latest_run
        from insightbot.task_runner import run_task

        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["summary_max_len"] = 50
        category = "🤖 数智前沿"
        candidate = {"title": "保留候选", "link": "https://example.com/keep"}
        monkeypatch.setenv("TASK_RUNS_FILE", str(tmp_path / "runs.jsonl"))
        with (
            patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[candidate]),
            patch("insightbot.editorial_pipeline.screen_global_candidates", return_value={"ok": True, "screened": [candidate]}),
            patch("insightbot.editorial_pipeline.assign_candidates_to_categories", return_value={
                "category_candidate_map": {category: [candidate]},
                "unassigned": [],
            }),
            patch("insightbot.editorial_pipeline.chat_completion", side_effect=replies) as mock_ai,
            patch("insightbot.editorial_pipeline.time.sleep"),
        ):
            result = run_task("Daily_brief", lambda: config, dry_run=False)

        assert result["ok"] and result["final_markdown"] == ""
        assert mock_ai.call_count == len(replies)
        record = get_latest_run("Daily_brief")
        finding = next(f for f in record["diagnosis"]["findings"] if f["type"] == "empty_final_output")
        section = finding["evidence"][0]["sections"][category]
        assert section["empty_reason"] == empty_reason
        if empty_reason == "model_request_failed":
            assert section["request_error_type"] == "TimeoutError"
        if empty_reason == "keep_rejected":
            assert section["keep_validation"] == [{
                "ref": "C001", "reason": "summary_overlong", "characters": 51, "limit": 50,
                "repair_status": "invalid_response", "repair_attempts": 3,
            }]
        assert "private response body" not in json.dumps(record)

    def test_invalid_ai_final_copy_is_dropped_without_code_fallback(self, silent_logger):
        candidates = [
            {
                "title": "Nike Reveals a World Cup Universe",
                "link": "https://example.com/nike",
                "summary": "Nike launches World Cup creative platform.",
                "priority_score": 0.9,
            },
        ]
        config = _editorial_config()
        raw = "C001 | KEEP | Nike Reveals a World Cup Unive... | Nike Reveals a World Cup Unive...，需关注其对品牌传播与消费沟通的影响 | 合格"

        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw):
            with patch("insightbot.editorial_pipeline.time.sleep"):
                result = select_for_category(
                    config=config,
                    category_name="💡 营销行业",
                    candidates=candidates,
                    logger=silent_logger,
                )

        assert result["status"] == "empty"
        assert result["selected_items"] == []

    def test_final_edit_parser_rejects_truncated_and_generic_fallback_copy(self):
        parsed = _parse_final_edit_lines(
            "C001 | KEEP | 标题... | 标题...，需关注其对品牌传播与消费沟通的影响 | bad\n"
            "C002 | KEEP | 完整标题 | 事件说明清楚，并给出具体营销启示 | ok\n"
            "C003 | DROP | - | - | low",
            {"C001", "C002", "C003"},
            title_max_len=30,
            summary_max_len=60,
        )
        assert "C001" not in parsed
        assert parsed["C002"]["status"] == "KEEP"
        assert parsed["C003"]["status"] == "DROP"

    def test_summary_parser_rejects_none_and_strips_markdown(self):
        parsed = _parse_summary_lines(
            "C001 | NONE\nC002 | 💡 *有效摘要内容*",
            {"C001", "C002"},
            summary_max_len=50,
        )
        assert parsed == {"C002": "有效摘要内容"}

    def test_cross_category_dedupe_helper_still_drops_repeated_topics(self):
        result = {
            "status": "success",
            "selected_items": [
                {"title": "小红书买下世界杯版权", "url": "https://example.com/1", "summary": "摘要"},
                {"title": "完全不同标题", "url": "https://example.com/2", "summary": "摘要"},
            ],
            "preview_markdown": "old",
        }
        filtered = _remove_cross_category_duplicates(
            result,
            seen_titles=["2026世界杯，为什么小红书买了"],
            category_name="🤖 数智前沿",
        )
        assert filtered["dedupe_dropped"] == 1
        assert [item["title"] for item in filtered["selected_items"]] == ["完全不同标题"]

    def test_stage4_prompt_includes_summary_buffer_and_editorial_constraints(self, silent_logger):
        candidates = [
            {
                "title": "测试标题",
                "link": "https://example.com/1",
                "summary": "原始摘要内容",
                "priority_score": 0.8,
            }
        ]
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["summary_max_len"] = 50
        raw = "C001 | KEEP | 测试主体发布新规则 | 新规则落地，品牌投放需补齐授权披露。 | ok"
        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw) as mock_llm:
            result = select_for_category(
                config=config,
                category_name="💡 营销行业",
                candidates=candidates,
                logger=silent_logger,
            )

        assert result["status"] == "success"
        prompt = mock_llm.call_args.kwargs["system_prompt"]
        assert "40 字以内（不得超过 50 字）" in prompt
        assert "禁止反问句" in prompt
        assert "同一事件若有多篇报道，只保留信息量最高的一条" in prompt
        assert "启示：" in prompt

    def test_respects_per_section_max_items_override(self, silent_logger):
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["selection"]["max_selected_items"] = 5
        config["sections"]["💡 营销行业"]["max_items"] = 3
        candidates = [
            {
                "title": f"候选{i}",
                "link": f"https://example.com/{i}",
                "summary": "原始摘要",
                "priority_score": 0.9 - i * 0.05,
            }
            for i in range(5)
        ]
        raw = "\n".join(
            f"C00{i + 1} | KEEP | 品牌发布策略动作{i} | 具体措施落地，影响代理商服务方式。 | ok"
            for i in range(5)
        )
        with patch("insightbot.editorial_pipeline.chat_completion", return_value=raw) as mock_llm:
            result = select_for_category(
                config=config,
                category_name="💡 营销行业",
                candidates=candidates,
                logger=silent_logger,
            )

        assert len(result["selected_items"]) == 3
        assert "保留最多 3 条" in mock_llm.call_args.kwargs["system_prompt"]

    def test_returns_empty_when_no_candidates(self, silent_logger):
        config = _editorial_config()
        result = select_for_category(
            config=config,
            category_name="💡 营销行业",
            candidates=[],
            logger=silent_logger,
        )
        assert result["status"] == "empty_candidates"

    def test_returns_empty_when_ai_final_edit_fails(self, silent_logger):
        candidates = [
            {
                "title": "测试标题",
                "link": "https://example.com/1",
                "summary": "原始摘要内容",
                "priority_score": 0.8,
            }
        ]
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.chat_completion", side_effect=TimeoutError("timeout")):
            with patch("insightbot.editorial_pipeline.time.sleep"):
                result = select_for_category(
                    config=config,
                    category_name="💡 营销行业",
                    candidates=candidates,
                    logger=silent_logger,
                )

        assert result["status"] == "empty"
        assert result["selected_items"] == []
        assert result["batches"][0]["status"] == "error"


# ---------- Orchestration: run_editorial_pipeline ----------


class TestRunEditorialPipeline:
    """测试完整流水线编排"""

    def test_returns_error_when_screening_fails(self, silent_logger):
        """全局初筛失败时整体返回错误"""
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[
            {"title": "新闻", "link": "https://example.com/1", "summary": "摘要"}
        ]):
            with patch("insightbot.editorial_pipeline.screen_global_candidates", return_value={
                "ok": False,
                "error": "API Error",
                "screened": [],
                "global_shortlist_size": 0,
                "selection_mode": "full",
                "batches": [],
                "system_prompt": "",
            }):
                result = run_editorial_pipeline(config=config, logger=silent_logger)

        assert result["ok"] is False
        assert result["error"] == "API Error"

    def test_runs_all_stages_when_enabled(self, silent_logger):
        """enabled=True 时应该执行所有阶段"""
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.build_global_candidates") as mock_build:
            with patch("insightbot.editorial_pipeline.screen_global_candidates") as mock_screen:
                with patch("insightbot.editorial_pipeline.assign_candidates_to_categories") as mock_assign:
                    with patch("insightbot.editorial_pipeline.select_for_category") as mock_select:
                        mock_build.return_value = [
                            {"title": "新闻", "link": "https://example.com/1", "summary": "摘要"}
                        ]
                        mock_screen.return_value = {
                            "ok": True,
                            "screened": [
                                {"title": "新闻", "link": "https://example.com/1", "summary": "摘要"}
                            ],
                            "global_shortlist_size": 1,
                            "selection_mode": "full",
                            "batches": [],
                            "system_prompt": "",
                            "error": None,
                        }
                        mock_assign.return_value = {
                            "ok": True,
                            "category_candidate_map": {"💡 营销行业": [], "🤖 数智前沿": []},
                            "unassigned": [],
                            "error": None,
                        }
                        mock_select.return_value = {"status": "empty_candidates", "selected_items": []}

                        result = run_editorial_pipeline(config=config, logger=silent_logger)

        mock_build.assert_called_once()
        mock_screen.assert_called_once()
        mock_assign.assert_called_once()
        assert result["ok"] is True

    def test_returns_full_debug_result(self, silent_logger):
        """应该返回完整的中间结果便于调试"""
        config = _editorial_config()

        with patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[]):
            with patch("insightbot.editorial_pipeline.screen_global_candidates", return_value={
                "ok": True,
                "screened": [],
                "global_shortlist_size": 0,
                "selection_mode": "empty",
                "batches": [],
                "system_prompt": "",
                "error": None,
            }):
                result = run_editorial_pipeline(config=config, logger=silent_logger)

        assert "global_candidates" in result
        assert "screened_result" in result
        assert "assignment_result" in result
        assert "category_results" in result
        assert "final_markdown" in result

    def test_curates_global_total_items_via_ai_when_over_limit(self, silent_logger, caplog):
        config = _editorial_config()
        config["sections"]["📢 政策导向"] = {
            "keywords": [],
            "source_hints": ["📢 政策导向"],
            "prompt": "政策规则",
            "max_items": 3,
        }
        config["ai"]["editorial_pipeline"]["max_total_items"] = 8

        def _cand(slug: str):
            return {"title": slug, "link": f"https://example.com/{slug}", "summary": "s", "priority_score": 0.9}

        cat_map = {
            "💡 营销行业": [_cand("m1"), _cand("m2"), _cand("m3"), _cand("m4")],
            "🤖 数智前沿": [_cand("a1"), _cand("a2"), _cand("a3"), _cand("a4")],
            "📢 政策导向": [_cand("p1"), _cand("p2"), _cand("p3")],
        }

        def fake_select(*, config, category_name, candidates, logger):
            items = [
                {
                    "title": c["title"],
                    "url": c["link"],
                    "summary": "事实动作与业务影响说明",
                    "image_url": "",
                }
                for c in candidates
            ]
            from insightbot.smart_brief_runner import _render_markdown
            return {
                "status": "success",
                "selected_items": items,
                "preview_markdown": _render_markdown(category_name, items),
                "candidate_count": len(candidates),
                "batches": [],
                "selection_mode": "ai_final_edit",
            }

        # 11 items mapped C001..C011 in section order:
        # C001..C004 (m1..m4), C005..C008 (a1..a4), C009..C011 (p1..p3)
        curation_reply = "\n".join([
            "C001 | KEEP | 保留",
            "C002 | KEEP | 保留",
            "C003 | KEEP | 保留",
            "C004 | DROP | 较弱",
            "C005 | KEEP | 保留",
            "C006 | KEEP | 保留",
            "C007 | KEEP | 保留",
            "C008 | DROP | 重复",
            "C009 | KEEP | 保留",
            "C010 | KEEP | 保留",
            "C011 | DROP | 较弱",
        ])

        with (
            patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[]),
            patch(
                "insightbot.editorial_pipeline.screen_global_candidates",
                return_value={"ok": True, "screened": [{}], "error": None},
            ),
            patch(
                "insightbot.editorial_pipeline.assign_candidates_to_categories",
                return_value={"ok": True, "category_candidate_map": cat_map, "unassigned": [], "error": None},
            ),
            patch("insightbot.editorial_pipeline.select_for_category", side_effect=fake_select),
            patch("insightbot.editorial_pipeline.chat_completion", return_value=curation_reply) as mock_llm,
        ):
            result = run_editorial_pipeline(config=config, logger=silent_logger)

        mock_llm.assert_called_once()
        assert result["ok"] is True
        counts = {
            cat: len(res["selected_items"])
            for cat, res in result["category_results"].items()
        }
        assert counts == {"💡 营销行业": 3, "🤖 数智前沿": 3, "📢 政策导向": 2}
        assert "https://example.com/m4" not in result["final_markdown"]
        assert "https://example.com/a4" not in result["final_markdown"]
        assert "https://example.com/p3" not in result["final_markdown"]
        assert "https://example.com/p2" in result["final_markdown"]
        assert "AI 全局总条数收口：11 -> 8 条（上限 8）" in caplog.text

    def test_global_curation_retries_when_ai_exceeds_limit_and_falls_back_without_ranking(
        self, silent_logger, caplog
    ):
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["max_total_items"] = 4
        cat_map = {
            "💡 营销行业": [{"title": f"m{i}", "link": f"https://example.com/m{i}", "summary": "s", "priority_score": 0.9} for i in range(3)],
            "🤖 数智前沿": [{"title": f"a{i}", "link": f"https://example.com/a{i}", "summary": "s", "priority_score": 0.8} for i in range(3)],
        }

        def fake_select(*, config, category_name, candidates, logger):
            items = [{"title": c["title"], "url": c["link"], "summary": "摘要", "image_url": ""} for c in candidates]
            from insightbot.smart_brief_runner import _render_markdown
            return {"status": "success", "selected_items": items, "preview_markdown": _render_markdown(category_name, items)}

        too_many_keeps = "\n".join(f"C00{i + 1} | KEEP | all" for i in range(6))
        with (
            patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[]),
            patch("insightbot.editorial_pipeline.screen_global_candidates", return_value={"ok": True, "screened": [{}], "error": None}),
            patch("insightbot.editorial_pipeline.assign_candidates_to_categories", return_value={"ok": True, "category_candidate_map": cat_map, "unassigned": [], "error": None}),
            patch("insightbot.editorial_pipeline.select_for_category", side_effect=fake_select),
            patch("insightbot.editorial_pipeline.time.sleep"),
            patch("insightbot.editorial_pipeline.chat_completion", return_value=too_many_keeps) as mock_llm,
        ):
            result = run_editorial_pipeline(config=config, logger=silent_logger)

        assert mock_llm.call_count == 3
        total = sum(len(res["selected_items"]) for res in result["category_results"].values())
        assert total == 6
        assert "AI 全局总条数收口失败，保留原板块终选 6 条" in caplog.text

    def test_unset_max_total_items_keeps_all_selected_items(self, silent_logger):
        config = _editorial_config()
        cat_map = {
            "💡 营销行业": [{"title": f"m{i}", "link": f"https://example.com/m{i}", "summary": "s", "priority_score": 0.9} for i in range(4)],
            "🤖 数智前沿": [{"title": f"a{i}", "link": f"https://example.com/a{i}", "summary": "s", "priority_score": 0.9} for i in range(4)],
        }

        def fake_select(*, config, category_name, candidates, logger):
            items = [{"title": c["title"], "url": c["link"], "summary": "摘要", "image_url": ""} for c in candidates]
            from insightbot.smart_brief_runner import _render_markdown
            return {"status": "success", "selected_items": items, "preview_markdown": _render_markdown(category_name, items)}

        with (
            patch("insightbot.editorial_pipeline.build_global_candidates", return_value=[]),
            patch("insightbot.editorial_pipeline.screen_global_candidates", return_value={"ok": True, "screened": [{}], "error": None}),
            patch("insightbot.editorial_pipeline.assign_candidates_to_categories", return_value={"ok": True, "category_candidate_map": cat_map, "unassigned": [], "error": None}),
            patch("insightbot.editorial_pipeline.select_for_category", side_effect=fake_select),
            patch("insightbot.editorial_pipeline.chat_completion") as mock_llm,
        ):
            result = run_editorial_pipeline(config=config, logger=silent_logger)

        mock_llm.assert_not_called()
        total = sum(len(res["selected_items"]) for res in result["category_results"].values())
        assert total == 8


# ---------- Rollout: enabled flag ----------

class TestEditorialPipelineEnabledFlag:
    """测试灰度开关：enabled=false 时旧流程不受影响"""

    def test_disabled_flag_preserved_in_config(self):
        """enabled=false 配置应该被正确读取"""
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["enabled"] = False
        editorial_config = config["ai"]["editorial_pipeline"]
        assert editorial_config.get("enabled") is False

    def test_assignment_respects_allow_multi_flag(self, silent_logger):
        """allow_multi_assign=False 时保持单归属"""
        config = _editorial_config()
        config["ai"]["editorial_pipeline"]["allow_multi_assign"] = False

        candidates = [
            {"title": "文章", "link": "https://example.com/1", "summary": "摘要"},
        ]

        with patch("insightbot.editorial_pipeline._assign_batch_once", return_value={
            "assignments": {"💡 营销行业": candidates, "🤖 数智前沿": []},
            "unassigned": [],
            "record": {"status": "success"},
        }) as mock_assign:
            assign_candidates_to_categories(
                config=config, screened_candidates=candidates, logger=silent_logger
            )
            call_kwargs = mock_assign.call_args[1]
            assert call_kwargs["allow_multi"] is False
