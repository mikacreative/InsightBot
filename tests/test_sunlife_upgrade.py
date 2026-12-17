"""Comprehensive unit tests for Phase 1 upstream `insightbot-adaptive` Sun Life upgrades."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml

from insightbot.adaptive_brief import (
    archive,
    cli,
    connectors,
    connectors_ext,
    deep_sources,
    delivery,
    mcp_client,
    models,
    podcast_transcript,
    renderer,
    runner,
    synthesizer,
)
from insightbot.control_tower.adapters import AdaptiveBriefAdapter, ControlConfig

TZ = ZoneInfo("Asia/Shanghai")
PRESETS_DIR = Path(__file__).resolve().parents[1] / "insightbot/adaptive_brief/sunlife_presets"


def _sunlife_profile() -> dict:
    return {
        "project_id": "sunlife",
        "display_name": "Sun Life 香港永明金融",
        "profile_rev": "20261217-01",
        "updated_at": "2026-12-17T10:00:00+08:00",
        "semantic": {
            "brand": "Sun Life 香港永明金融",
            "market": "香港及大湾区高净值家庭",
            "stage": "小红书内容矩阵增长",
            "competitors": ["AIA", "Prudential"],
            "core_questions": ["高净值家庭关注哪些长线议题？"],
            "boundaries": ["仅引用公开可核查信息"],
        },
        "procedural": {
            "max_findings": 6,
            "tone": "crisp_editorial",
            "sections": [
                {"name": "🏛️ 行业与竞品策略", "max_items": 2, "focus": "行业与监管"},
                {"name": "🏡 高净值家庭议题", "max_items": 2, "focus": "财富/健康/教育"},
                {"name": "🌏 全球财富与跨境趋势", "max_items": 2, "focus": "跨境与传承"},
            ],
            "taxonomy": {
                "pillars": ["财富", "传承", "下一代", "健康", "竞品与监管"],
                "xhs_columns": ["家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯"],
                "enable_horizon": True,
                "enable_content_seed": True,
            },
            "guidelines": [
                {"id": "G1", "rule": "INTERNAL_ONLY_GUIDELINE_DO_NOT_LEAK", "source": "initial", "updated_at": "2026-12-17"},
            ],
        },
        "schedule": {
            "enabled": True,
            "hour": 10,
            "minute": 30,
            "days_of_week": [0, 2, 4],
            "default_edition": "daily",
            "monthly_first_monday_edition": "monthly_xhs",
            "nth_weekday_overrides": [
                {"weekday": 0, "nth": [2, 4], "edition": "biweekly_podcast_book"},
            ],
        },
        "editions": {
            "daily": {
                "edition_title": "市场与策略简报",
                "subject_prefix": "Sun Life · 市场与策略简报",
                "connectors_only": ["web_search"],
            },
            "monthly_xhs": {
                "edition_title": "小红书月度专题",
                "subject_prefix": "Sun Life · 小红书月度专题",
                "connectors_only": ["web_search", "justone_xhs"],
            },
            "biweekly_podcast_book": {
                "edition_title": "播客与书单深潜专刊",
                "subject_prefix": "Sun Life · 播客与书单深潜专刊",
                "connectors_only": ["xiaoyuzhou_podcast", "book_pool"],
            },
        },
        "connectors": {
            "web_search": {"enabled": True, "queries": ["香港保险 2026"]},
            "xiaoyuzhou_podcast": {"enabled": False},
            "book_pool": {"enabled": False},
        },
        "delivery": {
            "recipient": "mika.wang@yggbi.com",
            "trusted_editors": ["mika.wang@yggbi.com"],
            "team_members": ["annie@yggbi.com", "tina@yggbi.com"],
            "publish_readonly_web": False,
            "publish_archive": True,
            "subject_prefix": "Sun Life · 市场与策略简报",
        },
    }


# ---------------- 1. Opt-in Taxonomy & ContentSeed ----------------


def test_opt_in_taxonomy_schema_token_bump_and_enum_validation():
    # Legacy profile without taxonomy -> exact clone of SYNTHESIS_SCHEMA
    legacy_prof = {"project_id": "legacy", "procedural": {"max_findings": 3}}
    legacy_schema = synthesizer._build_synthesis_schema(legacy_prof)
    assert legacy_schema == synthesizer.SYNTHESIS_SCHEMA
    assert "pillar" not in legacy_schema["properties"]["findings"]["items"]["properties"]

    # Opt-in Sun Life profile -> strict enums + content_seed + horizon injected
    prof = _sunlife_profile()
    tax_schema = synthesizer._build_synthesis_schema(prof)
    item_props = tax_schema["properties"]["findings"]["items"]["properties"]
    item_req = tax_schema["properties"]["findings"]["items"]["required"]
    assert item_props["pillar"]["enum"] == ["财富", "传承", "下一代", "健康", "竞品与监管"]
    assert item_props["xhs_column"]["enum"] == ["家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯"]
    assert "horizon" in item_props and "horizon" in item_req
    assert "seed_eligibility" in item_props and "seed_eligibility" in item_req
    assert item_props["seed_eligibility"]["enum"] == ["publishable_seed", "strategy_only"]
    assert "content_seed" in item_props and item_props["content_seed"]["additionalProperties"] is False

    # Backwards-compatible BriefPackage.from_dict on legacy JSON without new fields
    legacy_brief_dict = {
        "project_id": "demo",
        "display_name": "Demo",
        "issue_id": "20261201-r1",
        "round_label": "R1",
        "generated_at": "2026-12-01T10:30:00+08:00",
        "window_label": "30d",
        "scope_line": "scope",
        "profile_rev": "20261201-01",
        "adjustment_banner": "",
        "executive_summary": "exec",
        "delta_vs_previous": "delta",
        "findings": [
            {
                "finding_id": "finding-1",
                "source_subject": "AIA",
                "headline": "Old finding",
                "claim_type": "trend",
                "what_happened": ["Fact A"],
                "highlight_mechanism": "Mech",
                "brand_relevance": "Rel",
                "boundary": "B",
                "discussion_question": "Q?",
                "fact_ids": ["F001"],
            }
        ],
        "text_facts": [],
        "metric_facts": [],
        "connector_statuses": [],
        "active_guidelines": [],
    }
    restored = models.BriefPackage.from_dict(legacy_brief_dict)
    assert restored.findings[0].pillar == ""
    assert restored.findings[0].xhs_column == ""
    assert restored.findings[0].horizon == ""
    assert restored.findings[0].content_seed is None
    assert restored.findings[0].seed_eligibility == ""
    assert restored.studio_url == ""

    # synthesize_brief bumps max_output_tokens to 12288 and deterministically validates enums
    facts = [
        models.TextFact(
            fact_id="F001",
            connector="web_search",
            source_name="财新",
            title="跨境家庭多元资产配置升温",
            content="高净值家庭多元币种配置需求持续走高",
            content_level="web_article",
            url="https://example.com/1",
            published_at="2026-12-16",
        )
    ]
    fake_out = {
        "scope_line": "香港保险与高净值家庭观察",
        "executive_summary": "跨境家庭配置结构变化加速。",
        "delta_vs_previous": "新增多元币种配置维度。",
        "findings": [
            {
                "section": "🌏 全球财富与跨境趋势",
                "source_subject": "跨境高净值家庭",
                "headline": "多币种底仓成35-55岁家庭配置共识",
                "claim_type": "trend",
                "what_happened": ["家庭资产配置从单一收益转向跨币种稳健底座"],
                "highlight_mechanism": "多元币种缓冲周期波动",
                "brand_relevance": "强化高净值家庭长期规划内容",
                "boundary": "单季口径",
                "discussion_question": "多币种内容如何切入？",
                "fact_ids": ["F001"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "公开调研数据"}],
                "visual": {"kind": "none", "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
                "delta_note": "",
                "pillar": "财富",
                "xhs_column": "家业有明方",
                "horizon": "1–3 年长线影响：配置结构重塑",
                "seed_eligibility": "publishable_seed",
                "content_seed": {
                    "xhs_angle_title": "35岁后重构家庭底仓：多币种配置在防什么？",
                    "expansion_lines": ["对比单一币种与跨周期配置韧性", "拆解跨境家庭最在意的3个问题"],
                    "compliance_pitfall": "不承诺分红实现率与具体收益",
                },
            },
            {
                "section": "🏡 高净值家庭议题",
                "source_subject": "测试无效枚举",
                "headline": "无效枚举应被确定性清空",
                "claim_type": "insight",
                "what_happened": ["事实B"],
                "highlight_mechanism": "机制B",
                "brand_relevance": "启示B",
                "boundary": "边界B",
                "discussion_question": "问题B？",
                "fact_ids": ["F001"],
                "source_takeaways": [],
                "visual": {"kind": "none", "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
                "delta_note": "",
                "pillar": "非法支柱枚举",
                "xhs_column": "不存在栏目",
                "horizon": "短期观察",
                "seed_eligibility": "publishable_seed",
                "content_seed": {
                    "xhs_angle_title": "测试标题",
                    "expansion_lines": ["线1"],
                    "compliance_pitfall": "避坑1",
                },
            },
        ],
    }

    captured_kwargs: dict = {}

    def _fake_call_json(prompt, schema, **kwargs):
        captured_kwargs.update(kwargs)
        return fake_out, {"cost": "¥0.04", "model": "deepseek-v4.1-flash"}

    with patch.object(synthesizer.dmx_llm, "call_json", side_effect=_fake_call_json):
        brief = synthesizer.synthesize_brief(
            prof, [], facts, [], [models.ConnectorStatus("web_search", "ok", 1)],
            issue_id="20261217-r16", round_label="R16", window_label="近14天",
        )

    assert captured_kwargs["max_output_tokens"] == 12288
    assert brief.findings[0].pillar == ""  # sorted by section order: 🏡 高净值家庭议题 comes before 🌏 全球财富与跨境趋势
    by_hl = {f.headline: f for f in brief.findings}
    f_wealth = by_hl["多币种底仓成35-55岁家庭配置共识"]
    assert f_wealth.pillar == "财富"
    assert f_wealth.xhs_column == "家业有明方"
    assert f_wealth.horizon == "1–3 年长线影响：配置结构重塑"
    assert f_wealth.seed_eligibility == "publishable_seed"
    assert f_wealth.content_seed is not None
    assert f_wealth.content_seed.xhs_angle_title.startswith("35岁后重构家庭底仓")
    # Invalid enums deterministically cleared
    f_invalid = by_hl["无效枚举应被确定性清空"]
    assert f_invalid.pillar == ""
    assert f_invalid.xhs_column == ""


# ---------------- 2. Biweekly Schedule & Control Tower ----------------


def test_biweekly_nth_weekday_schedule_and_control_tower_text(tmp_path: Path):
    prof = _sunlife_profile()
    sched = models.parse_schedule_config(prof)
    assert sched["days_of_week"] == [0, 2, 4]
    assert sched["nth_weekday_overrides"] == [{"weekday": 0, "nth": [2, 4], "edition": "biweekly_podcast_book"}]

    # Jan 2027 Mondays: 4 (1st), 11 (2nd), 18 (3rd), 25 (4th)
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 4)) == "monthly_xhs"
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 11)) == "biweekly_podcast_book"
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 18)) == "daily"
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 25)) == "biweekly_podcast_book"
    # Wednesday & Friday -> daily
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 6)) == "daily"
    assert models.select_scheduled_edition(prof, today=dt.date(2027, 1, 8)) == "daily"

    # compute_next_run from Sunday Jan 10 -> Monday Jan 11 10:30 CST (biweekly_podcast_book)
    next_run = models.compute_next_run(prof, now=dt.datetime(2027, 1, 10, 12, 0, tzinfo=TZ))
    assert next_run == "2027-01-11 10:30 CST (biweekly_podcast_book)"

    # Control Tower adapter schedule_text & schedule_data
    pdir = tmp_path / "projects" / "sunlife"
    models.save_profile(pdir, prof)
    adapter = AdaptiveBriefAdapter(ControlConfig(adaptive_projects_root=tmp_path / "projects"))
    tasks = adapter.list_tasks(now=dt.datetime(2027, 1, 10, 12, 0, tzinfo=TZ))
    assert len(tasks) == 1
    assert "每周一、周三、周五 10:30" in tasks[0].schedule_text
    assert "第2、4周周一播客与书单深潜专刊" in tasks[0].schedule_text
    assert tasks[0].schedule_data["nth_weekday_overrides"] == [{"weekday": 0, "nth": [2, 4], "edition": "biweekly_podcast_book"}]


# ---------------- 3. XiaoyuzhouTranscriptProvider ----------------


def test_xiaoyuzhou_discovery_rejects_xyzfm_skips_paid_and_falls_back_to_next_data():
    assert "xiaoyuzhou_podcast" in connectors.CONNECTOR_REGISTRY
    assert "xiaoyuzhou_podcast" in mcp_client.LOCAL_ONLY_CONNECTORS

    today = dt.datetime.now(TZ).date()
    today_iso = today.isoformat()
    next_data_payload = {
        "props": {
            "pageProps": {
                "podcast": {
                    "title": "知行小酒馆",
                    "episodes": [
                        {
                            "eid": "eid_free_001",
                            "title": "EP100 家庭资产配置的底层逻辑",
                            "payType": "FREE",
                            "duration": 3600,
                            "pubDate": f"{today_iso}T08:00:00.000Z",
                            "enclosure": {"url": "https://media.xyzcdn.net/pid/ep100.m4a"},
                            "shownotes": "讨论35-55岁家庭如何建立抗周期资产底座。",
                        },
                        {
                            "eid": "eid_paid_002",
                            "title": "EP101 付费专属加餐",
                            "payType": "PAY_EPISODE",
                            "duration": 1800,
                            "pubDate": f"{today_iso}T08:00:00.000Z",
                            "enclosure": {"url": "https://media.xyzcdn.net/pid/ep101.m4a"},
                            "shownotes": "付费内容应被跳过。",
                        },
                    ],
                }
            }
        }
    }
    fake_html = f'<html><head><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data_payload)}</script></head></html>'.encode("utf-8")

    requested_urls: list[str] = []

    def _fake_http(url: str, *, timeout: int = 20, headers=None) -> bytes:
        requested_urls.append(url)
        if "127.0.0.1:1200/xiaoyuzhou/podcast/" in url:
            raise ConnectionRefusedError("RSSHub down")
        if "xiaoyuzhoufm.com/podcast/" in url:
            return fake_html
        raise AssertionError(f"Unexpected URL fetched: {url}")

    sources = [
        {"name": "禁止源", "official_rss": "https://feed.xyzfm.space/abcdef"},
        {"name": "知行小酒馆", "xiaoyuzhou_pid": "6013f9f58e2f7ee375cf4216", "pillar_hints": ["财富"]},
    ]
    with patch.object(podcast_transcript, "_http_get_bytes", side_effect=_fake_http):
        eps, notes = podcast_transcript.discover_episodes(sources, max_age_days=21, today=today)

    assert all("feed.xyzfm.space" not in u for u in requested_urls)
    assert any("rejected feed.xyzfm.space" in n for n in notes)
    assert len(eps) == 1
    assert eps[0].eid == "eid_free_001"
    assert eps[0].audio_url == "https://media.xyzcdn.net/pid/ep100.m4a"


def test_dashscope_paraformer_and_dmx_fallback_and_cache_and_map_reduce(tmp_path: Path):
    # 1. DashScope URL-direct async API (zero download / zero ffmpeg)
    ds_backend = podcast_transcript.DashScopeParaformerBackend(api_key="ds-test-key", poll_interval_s=0.0)
    transcript_json = {
        "transcripts": [
            {
                "sentences": [
                    {"begin_time": 65000, "speaker_id": 0, "text": "很多人高估了短期收益率，低估了家庭现金流韧性。"},
                    {"begin_time": 125000, "speaker_id": 1, "text": "35岁以后更需要提前留出健康与教育缓冲。"},
                ]
            }
        ]
    }

    def _fake_ds_req(url, *, method="GET", body=None, extra_headers=None):
        if method == "POST":
            assert body["model"] == "paraformer-v2"
            assert body["input"]["file_urls"] == ["https://media.xyzcdn.net/p/ep.mp3"]
            assert extra_headers and extra_headers.get("X-DashScope-Async") == "enable"
            return {"output": {"task_id": "task-123"}}
        return {
            "output": {
                "task_status": "SUCCEEDED",
                "results": [{"transcription_url": "https://dashscope.oss/result.json"}],
            }
        }

    with (
        patch.object(ds_backend, "_json_request", side_effect=_fake_ds_req),
        patch.object(podcast_transcript, "_http_get_bytes", return_value=json.dumps(transcript_json).encode("utf-8")),
    ):
        tr = ds_backend.transcribe("https://media.xyzcdn.net/p/ep.mp3", duration_seconds=3600)

    assert tr.backend == "dashscope_paraformer_v2"
    assert "[01:05] 说话人0:" in tr.text
    assert tr.est_cost_cny == 0.3

    # 2. DMXAPI fallback uploads audio & cleans up temp dir
    dmx_backend = podcast_transcript.DmxApiTranscribeBackend(api_key="dmx-test-key")

    class _FakeAudioResp:
        def __init__(self, data: bytes):
            self._buf = data
            self._done = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            if self._done:
                return b""
            self._done = True
            return self._buf

    with (
        patch.object(podcast_transcript.urllib.request, "urlopen", return_value=_FakeAudioResp(b"FAKE_MP3_BYTES")),
        patch.object(podcast_transcript.shutil, "which", return_value=None),
        patch.object(dmx_backend, "_upload_chunk", return_value="这是回退转写结果"),
    ):
        tr_fb = dmx_backend.transcribe("https://media.xyzcdn.net/p/ep.mp3", duration_seconds=1800)
    assert tr_fb.backend == "dmxapi_moss_transcribe"
    assert "这是回退转写结果" in tr_fb.text

    # 3. Full provider: cache chmod 600 + Map-Reduce >30k chunking + zero raw transcript leak + second run cache hit
    cache = podcast_transcript.TranscriptCache(tmp_path / "cache")
    long_raw_transcript = ("RAW_VERBATIM_UNIQUE_MARKER_LINE\n" * 1100)  # >34,000 chars -> triggers Map-Reduce!

    class _CountingBackend:
        name = "mock_dashscope"
        cost_per_minute_cny = 0.005

        def __init__(self):
            self.calls = 0

        def is_available(self):
            return True

        def estimate_cost_cny(self, duration_seconds: int) -> float:
            return 0.25

        def transcribe(self, audio_url: str, *, duration_seconds: int = 0):
            self.calls += 1
            return podcast_transcript.TranscriptResult(text=long_raw_transcript, backend=self.name, est_cost_cny=0.25)

    counting_be = _CountingBackend()
    ep = podcast_transcript.PodcastEpisode(
        eid="eid_long_001",
        podcast_name="不太保险",
        title="EP200 长寿时代的家庭现金流",
        url="https://www.xiaoyuzhoufm.com/episode/eid_long_001",
        audio_url="https://media.xyzcdn.net/p/ep200.mp3",
        published_at=dt.datetime.now(TZ).date().isoformat(),
        duration_seconds=3600,
        shownotes="简要 Shownotes",
    )

    llm_schemas_seen: list[str] = []

    def _fake_llm(prompt, schema, *, schema_name="", **kwargs):
        llm_schemas_seen.append(schema_name)
        if schema_name == "podcast_stage1_triage":
            return {"ranked": [{"eid": "eid_long_001", "score": 9.5, "reason": "高度相关"}]}, {}
        if schema_name == "podcast_transcript_map":
            return {
                "theses": ["分段核心论点"],
                "quotes": [{"timestamp": "12:30", "speaker": "嘉宾", "quote": "长寿最怕健康和现金流错配"}],
                "tensions": ["40岁夹心层压力"],
                "data_points": ["预期寿命提升"],
            }, {}
        return {
            "pillar_fit": "健康",
            "core_theses": ["长寿时代要重算30年退休现金流"],
            "counterintuitive_quotes": [{"timestamp": "12:30", "speaker": "嘉宾", "quote": "长寿最怕健康和现金流错配"}],
            "hnw_35_55_tensions": ["40岁同时面临父母照护与子女教育支出"],
            "verifiable_data_points": ["一线城市高龄护理成本持续上升"],
        }, {}

    provider = podcast_transcript.XiaoyuzhouTranscriptProvider(backends=[counting_be], cache=cache)
    with (
        patch.object(podcast_transcript, "discover_episodes", return_value=([ep], [])),
        patch.object(podcast_transcript.dmx_llm, "call_json", side_effect=_fake_llm),
    ):
        facts1, _, st1 = provider.collect({"enabled": True, "sources": [{"name": "不太保险", "xiaoyuzhou_pid": "p1"}]}, 1)
        facts2, _, st2 = provider.collect({"enabled": True, "sources": [{"name": "不太保险", "xiaoyuzhou_pid": "p1"}]}, 1)

    assert counting_be.calls == 1  # Second run hits cache -> zero double payment!
    assert "podcast_transcript_map" in llm_schemas_seen
    assert "podcast_transcript_digest" in llm_schemas_seen
    assert facts1[0].content_level == "podcast_transcript_digest"
    assert "RAW_VERBATIM_UNIQUE_MARKER_LINE" not in facts1[0].content
    assert "长寿时代要重算30年退休现金流" in facts1[0].content
    assert st2.est_cost_rmb == 0.0
    assert "1 cache hits" in st2.note
    cache_file = tmp_path / "cache" / "eid_long_001.json"
    assert cache_file.is_file()
    assert (os.stat(cache_file).st_mode & 0o777) == 0o600

    # 4. Graceful fallback to shownotes when ASR over-budget / unavailable
    overbudget_provider = podcast_transcript.XiaoyuzhouTranscriptProvider(backends=[], cache=podcast_transcript.TranscriptCache(tmp_path / "empty_cache"))
    with (
        patch.object(podcast_transcript, "discover_episodes", return_value=([ep], [])),
        patch.object(podcast_transcript.dmx_llm, "call_json", side_effect=_fake_llm),
    ):
        fb_facts, _, fb_st = overbudget_provider.collect({"enabled": True, "sources": [{"name": "不太保险", "xiaoyuzhou_pid": "p1"}]}, 1)
    assert fb_facts[0].content_level == "podcast_shownotes"
    assert "简要 Shownotes" in fb_facts[0].content
    assert "1 shownotes fallback" in fb_st.note


# ---------------- 4. BookPoolConnector ----------------


def test_book_pool_connector_full_history_rotation_and_clean_cycle(tmp_path: Path):
    assert "book_pool" in connectors.CONNECTOR_REGISTRY
    assert "book_pool" in mcp_client.LOCAL_ONLY_CONNECTORS

    cards_yaml = tmp_path / "book_cards.yaml"
    cards_yaml.write_text(
        yaml.safe_dump(
            {
                "books": [
                    {"id": "b1", "title": "书一", "author": "作者1", "year": "2023", "pillar": "健康", "core_insights": ["洞见1"]},
                    {"id": "b2", "title": "书二", "author": "作者2", "year": "2020", "pillar": "财富", "core_insights": ["洞见2"]},
                    {"id": "b3", "title": "书三", "author": "作者3", "year": "2021", "pillar": "传承", "core_insights": ["洞见3"]},
                    {"id": "b4", "title": "书四", "author": "作者4", "year": "2022", "pillar": "下一代", "core_insights": ["洞见4"]},
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    conn = connectors_ext.BookPoolConnector()
    used: list[str] = []

    # Round 1 -> b1, b2
    f1, _, st1 = conn.collect({"enabled": True, "cards_path": str(cards_yaml), "max_cards": 2, "used_pool_ids": used}, 1)
    assert [f.metrics["book_id"] for f in f1] == ["b1", "b2"]
    assert f1[0].content_level == "book_card"
    assert st1.est_cost_rmb == 0.0
    used.extend(f.metrics["book_id"] for f in f1)

    # Round 2 -> b3, b4
    f2, _, _ = conn.collect({"enabled": True, "cards_path": str(cards_yaml), "max_cards": 2, "used_pool_ids": used}, 1)
    assert [f.metrics["book_id"] for f in f2] == ["b3", "b4"]
    used.extend(f.metrics["book_id"] for f in f2)

    # Round 3 -> all 4 used, cycles cleanly back to b1, b2 with cycle_reset=True
    f3, _, st3 = conn.collect({"enabled": True, "cards_path": str(cards_yaml), "max_cards": 2, "used_pool_ids": used}, 1)
    assert [f.metrics["book_id"] for f in f3] == ["b1", "b2"]
    assert f3[0].metrics["cycle_reset"] is True
    assert "cycle_reset" in st3.note


# ---------------- 5 & 6. Renderer, Archive, Exports & Mail Claim Loop ----------------


def test_renderer_archive_exports_and_mail_claim_loop(tmp_path: Path):
    state_root = tmp_path / "projects"
    pdir = state_root / "sunlife"
    prof = _sunlife_profile()
    models.save_profile(pdir, prof)

    # Create two historical issues on disk + episodes in memory.json
    tf_book = models.TextFact(
        fact_id="F001",
        connector="book_pool",
        source_name="书单 · 《超越百岁》",
        title="《超越百岁》 · Peter Attia",
        content="健康寿命与生理寿命的剪刀差。",
        content_level="book_card",
        url="book://outlive-2023",
        published_at="2023",
    )
    tf_pod = models.TextFact(
        fact_id="F002",
        connector="xiaoyuzhou_podcast",
        source_name="播客 · 《不太保险》",
        title="EP200 长寿现金流 <script>alert(1)</script>",
        content="【播客全文精炼】核心论点：重算30年退休现金流。",
        content_level="podcast_transcript_digest",
        url="https://www.xiaoyuzhoufm.com/episode/ep200",
        published_at="2026-12-16",
    )

    brief1 = models.BriefPackage(
        project_id="sunlife",
        display_name="Sun Life 香港永明金融",
        issue_id="20261215-r14-aa11",
        round_label="R14",
        generated_at="2026-12-15T10:30:00+08:00",
        window_label="近14天",
        scope_line="公开行业与书单观察",
        profile_rev="20261217-01",
        adjustment_banner="",
        executive_summary="健康寿命议题升温。",
        delta_vs_previous="新增书单维度。",
        findings=[
            models.Finding(
                finding_id="finding-1",
                source_subject="《超越百岁》",
                headline="健康寿命剪刀差成高净值新焦虑",
                claim_type="insight",
                what_happened=["医学3.0强调45岁提前建立缓冲"],
                highlight_mechanism="从80岁目标倒推今天储备",
                brand_relevance="切入高端医疗与长寿规划内容",
                boundary="单一著作观点",
                discussion_question="如何切入健康支柱？",
                fact_ids=["F001", "F002"],
                source_takeaways={"F001": "健康寿命剪刀差", "F002": "播客全文精炼要点"},
                section="🏡 高净值家庭议题",
                pillar="健康",
                xhs_column="思考有明见",
                horizon="3–5 年长线趋势：长寿规划刚需化",
                content_seed=models.ContentSeed(
                    xhs_angle_title="45岁后比活得久更稀缺的是什么？",
                    expansion_lines=["拆解百岁十项全能清单", "算清健康寿命与财务缓冲关系"],
                    compliance_pitfall="不作医疗诊断承诺，禁用绝对化措辞",
                ),
            )
        ],
        text_facts=[tf_book, tf_pod],
        metric_facts=[],
        connector_statuses=[models.ConnectorStatus("web_search", "ok", 1, api_calls=2, est_cost_rmb=0.88)],
        active_guidelines=[{"id": "G1", "rule": "INTERNAL_ONLY_GUIDELINE_DO_NOT_LEAK", "source": "initial", "updated_at": "2026-12-17"}],
        evidence_url="https://mika.wang/ops-test/briefs/sunlife-20261215.html",
        edition="biweekly_podcast_book",
        edition_title="播客与书单深潜专刊",
        archive_url="https://mika.wang/ops-test/briefs/sunlife-archive.html",
        studio_url="https://mika.wang/sunlife-studio/",
    )
    brief2 = models.BriefPackage.from_dict({
        **brief1.to_dict(),
        "issue_id": "20261217-r15-bb22",
        "round_label": "R15",
        "generated_at": "2026-12-17T10:30:00+08:00",
        "edition": "daily",
        "edition_title": "市场与策略简报",
        "evidence_url": "https://mika.wang/ops-test/briefs/sunlife-20261217.html",
    })

    for b in (brief1, brief2):
        idir = pdir / "issues" / b.issue_id
        idir.mkdir(parents=True, exist_ok=True)
        (idir / "brief.json").write_text(json.dumps(b.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    delivery.record_episode(pdir, brief1, message_id="<msg-ep1@foxmail.com>", subject="Sun Life · 播客与书单深潜专刊｜健康寿命")
    delivery.record_episode(pdir, brief2, message_id="<msg-ep2@foxmail.com>", subject="Sun Life · 市场与策略简报｜最新")

    # Verify renderer: pills, teaser, seed-card, safe non-HTTP book:// link, archive_url, zero ops/XSS leak
    mail_html = renderer.render_email_html(brief1)
    mail_text = renderer.render_email_text(brief1)
    ev_html = renderer.render_evidence_html(brief1)

    for page in (mail_html, ev_html):
        assert "健康" in page
        assert "思考有明见" in page
        assert "45岁后比活得久更稀缺的是什么？" in page
        assert "https://mika.wang/ops-test/briefs/sunlife-archive.html" in page
        assert "href='book://outlive-2023'" not in page
        assert "<script>alert(1)</script>" not in page
        assert "INTERNAL_ONLY_GUIDELINE_DO_NOT_LEAK" not in page
        assert "0.88" not in page
        assert "20261217-01" not in page
        assert "R14" not in page
        assert "Profile" not in page

    assert "去永明内容工作台直接开工 →" in mail_html and "去永明内容工作台直接开工 →" in ev_html
    assert "https://mika.wang/sunlife-studio/" in mail_html and "https://mika.wang/sunlife-studio/" in ev_html
    assert "认领 #1" not in mail_html and "认领 #1" not in mail_text
    assert "seed-card" in ev_html
    assert "精选书单" in ev_html and "播客全文精炼" in ev_html
    assert "3–5 年长线趋势：长寿规划刚需化" in ev_html

    # Verify Claim Loop:
    # (a) Owner (trusted_editors) replying `认领 #1` to OLDER episode via In-Reply-To MUST NOT call LLM or mutate profile!
    with patch.object(delivery.dmx_llm, "call_json", side_effect=AssertionError("Claim must NEVER invoke LLM")):
        res_owner = delivery.process_feedback(
            pdir,
            sender_email="Mika <mika.wang@yggbi.com>",
            feedback_text="认领 #1 周四排期\n\nOn Tue wrote:\n> quoted text",
            reply_id="reply-claim-1",
            in_reply_to="<msg-ep1@foxmail.com>",
        )
    assert res_owner["status"] == "claim_updated"
    assert res_owner["profile_mutated"] is False
    assert res_owner["issue_id"] == "20261215-r14-aa11"  # Resolved exact older episode via In-Reply-To!
    assert models.load_profile(pdir)["profile_rev"] == "20261217-01"  # Profile untouched!

    # (b) Team member claiming & unclaiming on latest episode -> zero pending_owner_approval noise in Control Tower!
    res_team_claim = delivery.process_feedback(
        pdir,
        sender_email="Annie <annie@yggbi.com>",
        feedback_text="claim #1 我来跟进",
        reply_id="reply-claim-2",
        in_reply_to="<msg-ep2@foxmail.com>",
    )
    assert res_team_claim["status"] == "claim_updated"
    assert res_team_claim["issue_id"] == "20261217-r15-bb22"

    res_team_unclaim = delivery.process_feedback(
        pdir,
        sender_email="Annie <annie@yggbi.com>",
        feedback_text="释放 #1",
        reply_id="reply-unclaim-2",
        in_reply_to="<msg-ep2@foxmail.com>",
    )
    assert res_team_unclaim["status"] == "claim_updated"
    assert res_team_unclaim["claims"][0]["status"] == "unclaimed"

    # (c) External sender attempting `认领 #1` -> still strictly quarantined!
    res_ext = delivery.process_feedback(
        pdir,
        sender_email="Stranger <outsider@external.com>",
        feedback_text="认领 #1 我也要",
        reply_id="reply-ext-1",
    )
    assert res_ext["status"] == "quarantined_untrusted_sender"

    mem = models.load_memory(pdir)
    assert mem["team_suggestions"] == []  # Zero pending_owner_approval noise from claims!
    assert mem["seed_claims"]["20261215-r14-aa11:finding-1"]["status"] == "claimed"
    assert mem["seed_claims"]["20261217-r15-bb22:finding-1"]["status"] == "unclaimed"

    # Verify archive.py rebuild + atomic local publish + JSON contract + zero raw email leakage
    status_env = tmp_path / "status-push.env"
    local_pub = tmp_path / "automation-status"
    status_env.write_text(
        f"STATUS_PUSH_MODE=local\nSTATUS_PUSH_LOCAL_DIR={local_pub}\nSTATUS_PUSH_PATH=/ops-test\nBRIEF_PUBLIC_ORIGIN=https://mika.wang\n",
        encoding="utf-8",
    )
    with patch.object(delivery, "STATUS_PUSH_ENV", status_env):
        arch_res = archive.rebuild_archive_and_exports(pdir, publish_web=True, verify_public_url=False)

    assert arch_res["total_seeds"] == 2
    assert arch_res["archive_url"] == "https://mika.wang/ops-test/briefs/sunlife-archive.html"
    assert (local_pub / "briefs" / "sunlife-archive.html").is_file()

    latest_json = json.loads((pdir / "exports" / "seeds_latest.json").read_text(encoding="utf-8"))
    assert latest_json["schema_version"] == "1.0"
    assert latest_json["project_id"] == "sunlife"
    assert latest_json["window"] == "latest"
    assert len(latest_json["seeds"]) == 2
    by_id = {s["seed_id"]: s for s in latest_json["seeds"]}
    s1 = by_id["20261215-r14-aa11:finding-1"]
    assert s1["pillar"] == "健康"
    assert s1["xhs_column"] == "思考有明见"
    assert s1["content_seed"]["xhs_angle_title"] == "45岁后比活得久更稀缺的是什么？"
    assert s1["claim"]["status"] == "claimed"
    assert s1["claim"]["claimed_by"] == "mika.wang"  # Email domain stripped!
    assert "@yggbi.com" not in json.dumps(latest_json, ensure_ascii=False)
    assert (pdir / "exports" / "seeds_202612.json").is_file()

    arch_html = (local_pub / "briefs" / "sunlife-archive.html").read_text(encoding="utf-8")
    assert 'content="noindex,nofollow,noarchive"' in arch_html
    assert "INTERNAL_ONLY_GUIDELINE_DO_NOT_LEAK" not in arch_html
    assert "0.88" not in arch_html
    assert "@yggbi.com" not in arch_html


def test_poll_claims_and_dispatch_periodic_tick(tmp_path: Path):
    state_root = tmp_path / "projects"
    pdir = state_root / "sunlife"
    prof = _sunlife_profile()
    prof["delivery"]["publish_archive"] = True
    models.save_profile(pdir, prof)

    fake_poll = {
        "status": "ok",
        "scanned": 2,
        "matched": 1,
        "results": [{"status": "claim_updated", "sender": "annie@yggbi.com", "issue_id": "20261217-r15"}],
    }
    now_t1 = dt.datetime(2027, 1, 6, 11, 0, tzinfo=TZ)  # Not due for 10:30 brief, IS due for first claim poll
    now_t2 = dt.datetime(2027, 1, 6, 11, 5, tzinfo=TZ)  # Only 5 min later -> skip claim poll
    now_t3 = dt.datetime(2027, 1, 6, 11, 16, tzinfo=TZ)  # 16 min later -> poll again

    with (
        patch.object(runner.brief_delivery, "poll_imap_replies", return_value=fake_poll) as mock_poll,
        patch.object(runner.brief_archive, "rebuild_archive_and_exports", return_value={"total_seeds": 1}) as mock_rebuild,
    ):
        d1 = runner.dispatch_due_projects(state_root=state_root, now=now_t1, claim_poll_interval_minutes=15)
        d2 = runner.dispatch_due_projects(state_root=state_root, now=now_t2, claim_poll_interval_minutes=15)
        d3 = runner.dispatch_due_projects(state_root=state_root, now=now_t3, claim_poll_interval_minutes=15)

    assert len(d1["claim_polls"]) == 1 and d1["claim_polls"][0]["claims_updated"] == 1
    assert d1["claim_polls"][0]["archive_refreshed"] is True
    assert d2["claim_polls"] == []
    assert len(d3["claim_polls"]) == 1
    assert mock_poll.call_count == 2
    assert mock_rebuild.call_count == 2


def test_run_issue_tracks_book_pool_and_rebuilds_archive(tmp_path: Path):
    state_root = tmp_path / "projects"
    pdir = state_root / "sunlife"
    prof = _sunlife_profile()
    prof["delivery"]["publish_readonly_web"] = False
    prof["delivery"]["publish_archive"] = True
    models.save_profile(pdir, prof)
    (pdir / "book_cards.yaml").write_text((PRESETS_DIR / "book_cards.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    fake_llm_out = {
        "scope_line": "书单观察",
        "executive_summary": "长寿规划核心洞察。",
        "delta_vs_previous": "首期书单。",
        "findings": [
            {
                "section": "🏡 高净值家庭议题",
                "source_subject": "《超越百岁》",
                "headline": "健康寿命剪刀差值得前置规划",
                "claim_type": "insight",
                "what_happened": ["医学3.0强调中年提前建立缓冲"],
                "highlight_mechanism": "倒推法具象化长期目标",
                "brand_relevance": "适合作为健康支柱长线科普",
                "boundary": "单书视角",
                "discussion_question": "如何融入家庭健康清单？",
                "fact_ids": ["F001"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "百岁十项全能倒推法"}],
                "visual": {"kind": "none", "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
                "delta_note": "",
                "pillar": "健康",
                "xhs_column": "思考有明见",
                "horizon": "长期健康周期",
                "content_seed": {
                    "xhs_angle_title": "45岁后的健康寿命清单",
                    "expansion_lines": ["要点1", "要点2"],
                    "compliance_pitfall": "不作医疗诊断承诺",
                },
            }
        ],
    }

    with (
        patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_llm_out, {"cost": "¥0.01"})),
        patch.object(cli, "send_brief_email", return_value="<dry-run-msg@foxmail.com>"),
    ):
        res = cli.run_issue(
            "sunlife",
            edition="biweekly_podcast_book",
            send_email=False,
            publish_web=False,
            poll_replies_first=False,
            state_root=state_root,
            today=dt.date(2027, 1, 11),
        )

    assert res["edition"] == "biweekly_podcast_book"
    assert res["archive"] is not None
    assert (pdir / "exports" / "seeds_latest.json").is_file()
    assert (pdir / "exports" / "sunlife-archive.html").is_file()
    mem = models.load_memory(pdir)
    assert len(mem["used_pool_ids"]) == 2
    assert "outlive-2023" in mem["used_pool_ids"]


# ---------------- 7. Sun Life Reference Presets Validation ----------------


def test_sunlife_presets_yaml_integrity():
    books_doc = yaml.safe_load((PRESETS_DIR / "book_cards.yaml").read_text(encoding="utf-8"))
    books = books_doc["books"]
    assert 8 <= len(books) <= 12
    pillars = {b["pillar"] for b in books}
    assert {"财富", "传承", "下一代", "健康"}.issubset(pillars)

    pod_doc = yaml.safe_load((PRESETS_DIR / "podcast_sources.yaml").read_text(encoding="utf-8"))
    podcasts = pod_doc["podcasts"]
    assert len(podcasts) == 8
    for p in podcasts:
        assert "feed.xyzfm.space" not in str(p.get("official_rss") or "")
        assert p.get("official_rss") or p.get("xiaoyuzhou_pid")

    patch_doc = yaml.safe_load((PRESETS_DIR / "profile_upgrade_patch.yaml").read_text(encoding="utf-8"))
    sched = models.parse_schedule_config({"schedule": patch_doc["schedule"]})
    assert sched["days_of_week"] == [0, 2, 4]
    assert sched["nth_weekday_overrides"] == [{"weekday": 0, "nth": [2, 4], "edition": "biweekly_podcast_book"}]
    schema = synthesizer._build_synthesis_schema({"procedural": patch_doc["procedural_patch"]})
    assert len(schema["properties"]["findings"]["items"]["properties"]["pillar"]["enum"]) == 5
    assert len(schema["properties"]["findings"]["items"]["properties"]["xhs_column"]["enum"]) == 5
    assert patch_doc["delivery_patch"]["studio_url"] == "https://mika.wang/sunlife-studio/"


# ---------------- 8. Plan v4 Module A: Competitor/Strategy Routing & Studio CTA ----------------


def test_classify_seed_eligibility_and_synthesis_gating():
    # Strategy-only cases: competitor brands, agency meta, tax rumors, pillar, declared
    strategy_cases = [
        {"headline": "友邦说中国第一增长引擎在内地", "source_subject": "友邦", "pillar": "财富"},
        {"headline": "富卫加码大湾区高端医疗网络", "source_subject": "富卫", "pillar": "健康"},
        {"headline": "香港保险内容为什么好做？", "source_subject": "行业观察", "pillar": "财富"},
        {"headline": "保诚：征税传闻引热议", "source_subject": "保诚", "pillar": "传承"},
        {"headline": "海外税务筹划查税传闻解读", "source_subject": "跨境动态", "pillar": "传承"},
        {"headline": "小红书笔记日均曝光与投流起号打法", "source_subject": "运营拆解", "pillar": "财富"},
        {"headline": "AIA 与 FWD 渠道新政对比", "source_subject": "行业", "pillar": "财富"},
        {"headline": "Manulife / AXA / 万通 / 周大福人寿动作", "source_subject": "行业", "pillar": "财富"},
        {"headline": "香港保监局发布新指引", "source_subject": "监管动态", "pillar": "竞品与监管"},
        {"headline": "高净值长寿医学进展", "source_subject": "学术研究", "pillar": "健康", "seed_eligibility": "strategy_only"},
        {
            "headline": "高净值家庭资产配置观察",
            "source_subject": "行业报告",
            "pillar": "财富",
            "content_seed": {"xhs_angle_title": "保诚分红策略对比解读"},
        },
    ]
    for case in strategy_cases:
        assert synthesizer.classify_seed_eligibility(case) == "strategy_only", f"Should be strategy_only: {case}"

    # Publishable 4-pillar HNW cases (zero competitor names, zero agency meta, zero tax rumors)
    publishable_cases = [
        {"headline": "45岁后健康寿命剪刀差成高净值新焦虑", "source_subject": "《超越百岁》", "pillar": "健康"},
        {"headline": "跨代传承中家族宪章如何避免内耗", "source_subject": "家族治理研究", "pillar": "传承"},
        {"headline": "多阶段人生下国际教育家庭如何重算留白", "source_subject": "《百岁人生》", "pillar": "下一代"},
        {"headline": "守富与创富的两套逻辑：留出家庭容错空间", "source_subject": "《金钱心理学》", "pillar": "财富"},
    ]
    for case in publishable_cases:
        assert synthesizer.classify_seed_eligibility(case) == "publishable_seed", f"Should be publishable_seed: {case}"

    # synthesize_brief forces strategy_only and clears content_seed even if LLM mistakenly marks publishable_seed
    prof = _sunlife_profile()
    facts = [
        models.TextFact(
            fact_id="F001",
            connector="web_search",
            source_name="财经",
            title="友邦与保诚渠道动态",
            content="公开行业新闻",
            content_level="web_article",
            url="https://example.com/comp",
            published_at="2026-12-17",
        )
    ]
    fake_out = {
        "scope_line": "公开行业动态",
        "executive_summary": "同业竞争加剧。",
        "delta_vs_previous": "新观察。",
        "findings": [
            {
                "section": "🏛️ 行业与竞品策略",
                "source_subject": "友邦 AIA",
                "headline": "友邦说中国第一增长动力来自代理团队",
                "claim_type": "case",
                "what_happened": ["公开渠道数据更新"],
                "highlight_mechanism": "高产能队伍建设",
                "brand_relevance": "仅供内部策略对标",
                "boundary": "单季口径",
                "discussion_question": "我方如何差异化？",
                "fact_ids": ["F001"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "财报披露"}],
                "visual": {"kind": "none", "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
                "delta_note": "",
                "pillar": "竞品与监管",
                "xhs_column": "新事有明讯",
                "horizon": "1–2 年渠道竞争",
                "seed_eligibility": "publishable_seed",  # Deliberate LLM mistake -> must be overridden!
                "content_seed": {
                    "xhs_angle_title": "友邦为什么这么强？",
                    "expansion_lines": ["不应保留的切口"],
                    "compliance_pitfall": "避坑",
                },
            }
        ],
    }
    with patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_out, {"cost": "¥0.01"})):
        brief = synthesizer.synthesize_brief(
            prof, [], facts, [], [models.ConnectorStatus("web_search", "ok", 1)],
            issue_id="20261217-r18", round_label="R18", window_label="近14天",
        )
    assert len(brief.findings) == 1
    assert brief.findings[0].seed_eligibility == "strategy_only"
    assert brief.findings[0].content_seed is None


def test_archive_eligibility_backfill_renderer_strategy_only_and_cli_studio_url(tmp_path: Path):
    state_root = tmp_path / "projects"
    pdir = state_root / "sunlife"
    prof = _sunlife_profile()
    prof["delivery"]["studio_url"] = "https://mika.wang/sunlife-studio/"
    models.save_profile(pdir, prof)

    # Write a legacy historical brief.json WITHOUT `seed_eligibility` field (1 competitor + 1 HNW)
    legacy_brief = {
        "project_id": "sunlife",
        "display_name": "Sun Life 香港永明金融",
        "issue_id": "20261216-r14-legacy",
        "round_label": "R14",
        "generated_at": "2026-12-16T10:30:00+08:00",
        "window_label": "近14天",
        "scope_line": "历史回填测试",
        "profile_rev": "20261216-01",
        "adjustment_banner": "",
        "executive_summary": "综述",
        "delta_vs_previous": "对比",
        "evidence_url": "https://mika.wang/ops-test/briefs/legacy.html",
        "edition": "daily",
        "edition_title": "市场与策略简报",
        "findings": [
            {
                "finding_id": "finding-1",
                "source_subject": "保诚",
                "headline": "保诚：征税传闻后的市场情绪观察",
                "claim_type": "signal",
                "what_happened": ["市场关注跨境税务讨论"],
                "highlight_mechanism": "敏感议题放大讨论",
                "brand_relevance": "内部关注口径边界",
                "boundary": "公开讨论",
                "discussion_question": "如何回应？",
                "fact_ids": [],
                "pillar": "竞品与监管",
                "xhs_column": "新事有明讯",
                "content_seed": {
                    "xhs_angle_title": "不应暴露给写手的竞品切口",
                    "expansion_lines": ["不应暴露1"],
                    "compliance_pitfall": "避坑",
                },
            },
            {
                "finding_id": "finding-2",
                "source_subject": "长寿医学研究",
                "headline": "45岁高净值家庭健康储备时间线",
                "claim_type": "insight",
                "what_happened": ["预防医学支出占比逐年提升"],
                "highlight_mechanism": "前置干预降低尾部风险",
                "brand_relevance": "契合健康支柱长线科普",
                "boundary": "公开报告",
                "discussion_question": "切口如何落地？",
                "fact_ids": [],
                "pillar": "健康",
                "xhs_column": "思考有明见",
                "content_seed": {
                    "xhs_angle_title": "45岁后家庭健康预算怎么排？",
                    "expansion_lines": ["拆解三阶段健康缓冲"],
                    "compliance_pitfall": "不作医疗诊断承诺",
                },
            },
        ],
        "text_facts": [],
        "metric_facts": [],
        "connector_statuses": [],
        "active_guidelines": [],
    }
    idir = pdir / "issues" / "20261216-r14-legacy"
    idir.mkdir(parents=True, exist_ok=True)
    (idir / "brief.json").write_text(json.dumps(legacy_brief, ensure_ascii=False, indent=2), encoding="utf-8")

    # Archive rebuild must backfill seed_eligibility & strip content_seed on strategy_only
    archive.rebuild_archive_and_exports(pdir, publish_web=False)
    latest = json.loads((pdir / "exports" / "seeds_latest.json").read_text(encoding="utf-8"))
    by_id = {s["seed_id"]: s for s in latest["seeds"]}

    comp_seed = by_id["20261216-r14-legacy:finding-1"]
    assert comp_seed["seed_eligibility"] == "strategy_only"
    assert comp_seed["content_seed"]["xhs_angle_title"] == ""
    assert comp_seed["content_seed"]["expansion_lines"] == []

    hnw_seed = by_id["20261216-r14-legacy:finding-2"]
    assert hnw_seed["seed_eligibility"] == "publishable_seed"
    assert hnw_seed["content_seed"]["xhs_angle_title"] == "45岁后家庭健康预算怎么排？"

    arch_html = (pdir / "exports" / "sunlife-archive.html").read_text(encoding="utf-8")
    assert "仅看可发选题" in arch_html and "含策略参考" in arch_html
    assert "策略参考" in arch_html and "可发选题" in arch_html
    assert "不应暴露给写手的竞品切口" not in arch_html

    # Renderer hides content_seed and renders `仅供策略参考` on strategy_only + studio_url CTA
    brief_obj = models.BriefPackage.from_dict(legacy_brief)
    brief_obj.studio_url = "https://mika.wang/sunlife-studio/"
    brief_obj.findings[0].seed_eligibility = "strategy_only"
    brief_obj.findings[1].seed_eligibility = "publishable_seed"

    email_html = renderer.render_email_html(brief_obj)
    email_text = renderer.render_email_text(brief_obj)
    ev_html = renderer.render_evidence_html(brief_obj)

    for view in (email_html, email_text, ev_html):
        assert "仅供策略参考" in view
        assert "不应暴露给写手的竞品切口" not in view
        assert "45岁后家庭健康预算怎么排？" in view
        assert "去永明内容工作台直接开工 →" in view
        assert "https://mika.wang/sunlife-studio/" in view
        assert "认领 #1" not in view

    # cli.run_issue hydrates brief.studio_url from profile.delivery.studio_url
    fake_facts = [
        models.TextFact(
            fact_id="F001",
            connector="web_search",
            source_name="财新",
            title="长寿健康观察",
            content="正文",
            content_level="web_article",
            url="https://example.com/h1",
            published_at="2026-12-17",
        )
    ]
    fake_llm = {
        "scope_line": "观察",
        "executive_summary": "总结",
        "delta_vs_previous": "对比",
        "findings": [
            {
                "section": "🏡 高净值家庭议题",
                "source_subject": "长寿医学",
                "headline": "健康储备提前至45岁",
                "claim_type": "insight",
                "what_happened": ["早筛与预防支出上升"],
                "highlight_mechanism": "前置干预",
                "brand_relevance": "健康内容契合",
                "boundary": "单源",
                "discussion_question": "如何切入？",
                "fact_ids": ["F001"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "公开资料"}],
                "visual": {"kind": "none", "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
                "delta_note": "",
                "pillar": "健康",
                "xhs_column": "思考有明见",
                "horizon": "长期趋势",
                "seed_eligibility": "publishable_seed",
                "content_seed": {
                    "xhs_angle_title": "45岁健康预算清单",
                    "expansion_lines": ["要点1"],
                    "compliance_pitfall": "不作医疗诊断",
                },
            }
        ],
    }
    with (
        patch.object(cli, "collect_all", return_value=(fake_facts, [], [models.ConnectorStatus("web_search", "ok", 1)])),
        patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_llm, {"cost": "¥0.01"})),
        patch.object(cli, "send_brief_email", return_value="<msg-studio-cta@foxmail.com>"),
    ):
        run_res = cli.run_issue(
            "sunlife",
            edition="daily",
            send_email=False,
            publish_web=False,
            poll_replies_first=False,
            state_root=state_root,
            today=dt.date(2026, 12, 17),
        )
    assert run_res["studio_url"] == "https://mika.wang/sunlife-studio/"
    saved_email = (Path(run_res["local_dir"]) / "email.html").read_text(encoding="utf-8")
    saved_ev = (Path(run_res["local_dir"]) / "evidence.html").read_text(encoding="utf-8")
    assert "去永明内容工作台直接开工 →" in saved_email
    assert "去永明内容工作台直接开工 →" in saved_ev


# ---------------- 9. Plan A Upgrade 4: Deep Sources Library & On-Demand Transcript Mining ----------------


def test_rebuild_deep_sources_books_podcasts_cache_hit_and_zero_raw_leak(tmp_path: Path):
    pdir = tmp_path / "projects" / "sunlife"
    cache_dir = tmp_path / "podcast_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    models.save_profile(pdir, _sunlife_profile())
    (pdir / "book_cards.yaml").write_text((PRESETS_DIR / "book_cards.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    # Seed 1 cached podcast transcript (>30k chars to exercise Map-Reduce)
    raw_marker = "VERBATIM_SECRET_TRANSCRIPT_BODY_LINE"
    ep_payload = {
        "eid": "ep_deep_001",
        "podcast_name": "知行小酒馆",
        "title": "EP188 40岁家庭如何搭建抗周期财富底座",
        "url": "https://www.xiaoyuzhoufm.com/episode/ep_deep_001",
        "published_at": "2026-12-16",
        "duration_seconds": 4200,
        "backend": "dashscope_paraformer_v2",
        "transcript_text": (f"[01:20] 说话人0: {raw_marker}\n" * 900),
    }
    ep_path = cache_dir / "ep_deep_001.json"
    ep_path.write_text(json.dumps(ep_payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(ep_path, 0o600)

    llm_calls: list[str] = []

    def _fake_llm(prompt, schema, *, schema_name="", **kwargs):
        llm_calls.append(schema_name)
        if schema_name == "deep_source_podcast_slices_map":
            return {
                "candidate_topics": [
                    {
                        "topic_title": "40岁家庭现金流缓冲带",
                        "pillar": "财富",
                        "core_insight": "高净值家庭先留足3年流动性，再做长期复利配置。",
                        "quotes": ["[12:10] 先保证不被迫在低点卖资产，复利才成立。"],
                        "data_points": ["预留36个月家庭刚性开支作为安全垫"],
                    }
                ]
            }, {}
        return {
            "summary": "深度拆解35-55岁家庭如何在周期波动中平衡流动性和长期传承。",
            "slices": [
                {
                    "topic_title": "40岁家庭现金流缓冲带",
                    "pillar": "财富",
                    "xhs_column": "家业有明方",
                    "core_insight": "高净值家庭先留足3年流动性，再谈长期复利配置。",
                    "quotes": ["[12:10] 先保证不被迫在低点卖资产，复利才成立。"],
                    "data_points": ["36个月家庭刚性开支安全垫"],
                    "xhs_angle_hint": "为什么越富裕的家庭越重视『不被迫卖资产』的底气？",
                    "compliance_watchout": "仅作家庭配置理念讨论，不承诺保证收益。",
                },
                {
                    "topic_title": "跨代传承前先做家庭财务透明沟通",
                    "pillar": "传承",
                    "xhs_column": "时间有明迹",
                    "core_insight": "提前让配偶和子女理解家庭资产结构，比事后分配更能减少摩擦。",
                    "quotes": ["[34:05] 很多传承纠纷不是钱不够，而是没人提前说过规则。"],
                    "data_points": [],
                    "xhs_angle_hint": "什么时候该和下一代开第一次家庭财务会议？",
                    "compliance_watchout": "涉及具体法律与税务安排需咨询持牌专业人士。",
                },
                {
                    "topic_title": "中年父母的长寿健康预算重算",
                    "pillar": "健康",
                    "xhs_column": "思考有明见",
                    "core_insight": "照护高龄父母的真实账单，正在倒逼40岁人群提前规划长期护理。",
                    "quotes": ["[51:20] 医疗技术拉长的是寿命，但体面靠的是提前十年的储备。"],
                    "data_points": ["一线城市高龄照护年支出压力上升"],
                    "xhs_angle_hint": "给父母算完这笔照护账，40岁才懂长寿规划的意义",
                    "compliance_watchout": "不作医疗诊断或理赔承诺。",
                },
                {
                    "topic_title": "友邦与保诚渠道打法对比八卦",
                    "pillar": "财富",
                    "xhs_column": "新事有明讯",
                    "core_insight": "竞品对比内容应被确定性过滤掉。",
                    "quotes": [],
                    "data_points": [],
                    "xhs_angle_hint": "友邦为什么比保诚强？",
                    "compliance_watchout": "不可外发",
                },
            ],
        }, {}

    # Run 1: extracts slices via LLM + writes chmod 600 .slices.json
    out_path = deep_sources.rebuild_deep_sources(pdir, cache_dir=cache_dir, allow_llm=True, llm_caller=_fake_llm)
    assert out_path == pdir / "exports" / "deep_sources.json"
    assert "deep_source_podcast_slices_map" in llm_calls
    assert "deep_source_podcast_slices" in llm_calls

    slices_cache = cache_dir / "ep_deep_001.slices.json"
    assert slices_cache.is_file()
    assert (os.stat(slices_cache).st_mode & 0o777) == 0o600

    raw_exported = out_path.read_text(encoding="utf-8")
    assert raw_marker not in raw_exported  # Zero raw verbatim transcript leakage!
    assert "友邦与保诚" not in raw_exported  # Competitor slice deterministically stripped!

    data = json.loads(raw_exported)
    assert data["schema_version"] == "1.0"
    assert data["project_id"] == "sunlife"
    assert data["counts"]["books"] == 10
    assert data["counts"]["podcasts"] == 1
    assert data["counts"]["total_slices"] >= 30

    books = [s for s in data["sources"] if s["kind"] == "book"]
    assert len(books) == 10
    for b in books:
        assert b["source_id"].startswith("book:")
        assert 2 <= len(b["slices"]) <= 4
        assert b["has_full_transcript"] is False

    podcasts = [s for s in data["sources"] if s["kind"] == "podcast"]
    assert len(podcasts) == 1
    pod = podcasts[0]
    assert pod["source_id"] == "podcast:ep_deep_001"
    assert pod["episode_id"] == "ep_deep_001"
    assert pod["has_full_transcript"] is True
    assert len(pod["slices"]) == 3
    assert "transcript_text" not in pod

    # Run 2: .slices.json cache hit -> 0 LLM calls!
    def _must_not_call(*args, **kwargs):
        raise AssertionError("Should hit .slices.json cache with 0 LLM calls")

    out_path2 = deep_sources.rebuild_deep_sources(pdir, cache_dir=cache_dir, allow_llm=True, llm_caller=_must_not_call)
    assert json.loads(out_path2.read_text(encoding="utf-8"))["counts"]["podcasts"] == 1

    # Run 3: allow_llm=False on a new uncached episode falls back gracefully & does not write .slices.json
    ep2_path = cache_dir / "ep_deep_002.json"
    ep2_path.write_text(
        json.dumps(
            {
                "eid": "ep_deep_002",
                "podcast_name": "不太保险",
                "title": "EP201 退休现金流三阶段",
                "published_at": "2026-12-17",
                "transcript_text": "RAW_BODY_2",
                "digest": {
                    "pillar_fit": "健康",
                    "core_theses": ["退休现金流需要拆成三个阶段管理"],
                    "counterintuitive_quotes": [{"timestamp": "08:15", "quote": "越早拆分阶段越不焦虑"}],
                    "verifiable_data_points": [],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    arch_res = archive.rebuild_archive_and_exports(pdir, publish_web=False, podcast_cache_dir=cache_dir)
    assert Path(arch_res["deep_sources_json"]).is_file()
    assert not (cache_dir / "ep_deep_002.slices.json").exists()
    ds_after_arch = json.loads(Path(arch_res["deep_sources_json"]).read_text(encoding="utf-8"))
    assert ds_after_arch["counts"]["podcasts"] == 2
    assert "RAW_BODY_2" not in Path(arch_res["deep_sources_json"]).read_text(encoding="utf-8")


def test_mine_cached_transcript_chunking_and_path_traversal_rejection(tmp_path: Path):
    import pytest

    cache_dir = tmp_path / "podcast_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Path traversal attempts must be strictly rejected
    for bad_id in ("../etc/passwd", "foo/bar", "a\\b", "..", "", "ep..evil"):
        with pytest.raises(ValueError):
            deep_sources.mine_cached_transcript(bad_id, "养老规划", cache_dir=cache_dir)

    # Missing episode returns clean ok=False
    missing = deep_sources.mine_cached_transcript("ep_not_found", "养老规划", cache_dir=cache_dir)
    assert missing["ok"] is False

    # Valid cached episode (>30k chars -> chunked Map-Reduce)
    raw_marker = "NEVER_LEAK_THIS_RAW_LINE"
    (cache_dir / "ep_mine_01.json").write_text(
        json.dumps(
            {
                "eid": "ep_mine_01",
                "podcast_name": "纵横四海",
                "title": "EP88 长寿医学与健康寿命",
                "transcript_text": (f"[02:00] {raw_marker} 讨论中年体检与心血管预防。\n" * 1000),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    schemas_seen: list[str] = []

    def _fake_mine_llm(prompt, schema, *, schema_name="", **kwargs):
        schemas_seen.append(schema_name)
        if schema_name == "deep_source_mine_chunk":
            return {
                "relevant": True,
                "points": ["45岁后心血管与代谢早筛性价比最高"],
                "quotes": ["[14:20] 健康寿命决定退休后的生活质量"],
                "data_points": ["建议40岁后每年跟踪关键代谢指标"],
            }, {}
        return {
            "found_relevant": True,
            "summary": "节目强调45岁是拉齐健康寿命与生理寿命的关键窗口期。",
            "key_points": ["提前关注心血管与代谢指标", "把健康支出纳入家庭长期预算"],
            "quotes": ["[14:20] 健康寿命决定退休后的生活质量", "[42:10] 晚年体面靠的是中年提前十年建立的缓冲"],
            "data_points": ["40岁起建立年度核心指标基线"],
            "xhs_angle_ideas": ["45岁后的家庭健康账单：为什么预防比事后补救更省心？"],
            "compliance_watchout": "仅作健康管理理念科普，不作医疗诊断建议。",
        }, {}

    res = deep_sources.mine_cached_transcript(
        "ep_mine_01",
        "45岁健康寿命与家庭预算",
        cache_dir=cache_dir,
        llm_caller=_fake_mine_llm,
    )
    assert res["ok"] is True
    assert res["episode_id"] == "ep_mine_01"
    assert res["show_name"] == "纵横四海"
    assert res["title"] == "EP88 长寿医学与健康寿命"
    assert res["quotes_count"] == 2
    assert "deep_source_mine_chunk" in schemas_seen
    assert "deep_source_mine_final" in schemas_seen
    assert "45岁是拉齐健康寿命与生理寿命的关键窗口期" in res["extracted_markdown"]
    assert raw_marker not in res["extracted_markdown"]
    assert "transcript_text" not in res
