"""Unit tests for the Unified Adaptive Intelligence Briefing Engine (MVP v2)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from insightbot.adaptive_brief import delivery, models, renderer, synthesizer


def _sample_profile() -> dict:
    return {
        "project_id": "demo",
        "display_name": "Demo Brand",
        "version": 1,
        "updated_at": "2026-12-02T16:00:00+08:00",
        "semantic": {
            "brand": "Demo Brand",
            "market": "HK/CN",
            "stage": "Launch",
            "competitors": ["CompA", "CompB"],
            "core_questions": ["What are competitors doing?"],
            "boundaries": ["Public facts only"],
        },
        "procedural": {
            "max_findings": 2,
            "tone": "concise",
            "guidelines": [
                {"id": "G1", "rule": "Focus on trends and audience shifts", "source": "initial", "updated_at": "2026-12-02"},
            ],
        },
        "connectors": {
            "web_search": {"enabled": True, "queries": ["Demo Brand 2026"]},
            "justone_xhs": {"enabled": True, "keywords": ["Demo Brand"], "max_comment_calls": 2},
        },
        "delivery": {
            "recipient": "owner@example.com",
            "trusted_editors": ["owner@example.com"],
            "team_members": ["planner@example.com"],
            "publish_readonly_web": False,
            "subject_prefix": "Demo Brief",
        },
    }


def test_synthesis_drops_ungrounded_and_parses_visual():
    profile = _sample_profile()
    facts = [
        models.TextFact(
            fact_id="F001",
            connector="web_search",
            source_name="News",
            title="Real update",
            content="Verified content",
            content_level="web_article",
            url="https://example.com/1",
            published_at="2026-12-01",
            query="Demo Brand",
        )
    ]
    fake_llm_out = {
        "scope_line": "聚焦中国内地营销趋势与目标人群观察",
        "executive_summary": "Summary",
        "delta_vs_previous": "First issue",
        "findings": [
            {
                "source_subject": "CompA 中国内地策略",
                "headline": "Grounded finding",
                "claim_type": "case",
                "what_happened": ["Bullet 1", "Bullet 2"],
                "highlight_mechanism": "Strong mechanism",
                "brand_relevance": "Implication for Demo Brand",
                "boundary": "Single source",
                "discussion_question": "Next?",
                "fact_ids": ["F001", "F999"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "Key verified takeaway"}],
                "visual": {
                    "kind": "timeline_steps",
                    "title": "Campaign 节奏拆解",
                    "subtitle": "2026 公开节点",
                    "unit": "",
                    "bars": [],
                    "columns": [],
                    "rows": [],
                    "steps": [{"stage": "Q3", "label": "预热", "detail": "话题种草"}],
                },
                "delta_note": "",
            },
            {
                "source_subject": "Fake",
                "headline": "Hallucinated finding",
                "claim_type": "trend",
                "what_happened": ["Fake bullet"],
                "highlight_mechanism": "None",
                "brand_relevance": "None",
                "boundary": "None",
                "discussion_question": "",
                "fact_ids": ["F888"],
                "source_takeaways": [],
                "visual": {
                    "kind": "bar_chart",
                    "title": "No",
                    "subtitle": "",
                    "unit": "",
                    "bars": [],
                    "columns": [],
                    "rows": [],
                    "steps": [],
                },
                "delta_note": "",
            },
        ],
    }
    with patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_llm_out, {"cost": "¥0.01"})):
        brief = synthesizer.synthesize_brief(
            profile, [], facts, [], [models.ConnectorStatus("web_search", "ok", facts_count=1)],
            issue_id="20261202-r1", round_label="R1", window_label="30d",
        )
    assert len(brief.findings) == 1
    assert brief.findings[0].source_subject == "CompA 中国内地策略"
    assert brief.findings[0].fact_ids == ["F001"]
    assert brief.findings[0].visual is not None
    assert brief.findings[0].visual.kind == "timeline_steps"


def test_renderer_hides_ops_noise_and_escapes_xss():
    tf_web = models.TextFact(
        fact_id="F001",
        connector="web_search",
        source_name="News <script>alert(1)</script>",
        title="Article </script><b>Title</b>",
        content="VERY LONG RAW SEARCH ARTICLE BODY THAT SHOULD NOT BE DUMPED VERBATIM ON WEB PAGE",
        content_level="web_article",
        url="https://example.com/a1",
        published_at="2026-12-01",
        query="test",
    )
    tf_xhs = models.TextFact(
        fact_id="F002",
        connector="justone_xhs",
        source_name="小红书 · BuyerA",
        title="真实体验帖",
        content="正文核心体验分享",
        content_level="full_body",
        url="https://www.xiaohongshu.com/explore/abc123",
        published_at="2026-12-01",
        query="test",
        metrics={"likes": 12, "collects": 5, "comments": 3, "shares": 1, "engagement": 21},
        comments=[{"author": "UserA", "content": "Real buyer comment", "likes": 4, "sub_replies": []}],
    )
    brief = models.BriefPackage(
        project_id="demo",
        display_name="Demo Brand",
        issue_id="20261202-r4",
        round_label="R4",
        generated_at="2026-12-02T17:50:00+08:00",
        window_label="30d",
        scope_line="聚焦中国内地营销趋势与目标人群观察",
        profile_rev="20261202-04",
        adjustment_banner="叙事改从来源出发并加入图表",
        executive_summary="Exec summary",
        delta_vs_previous="New delta",
        findings=[
            models.Finding(
                finding_id="finding-1",
                source_subject="CompA 中国策略",
                headline="Test headline",
                claim_type="case",
                what_happened=["要点一", "要点二"],
                highlight_mechanism="清晰亮点机制",
                brand_relevance="对 Demo Brand 启示",
                boundary="Test boundary",
                discussion_question="Test Q?",
                fact_ids=["F001", "F002"],
                source_takeaways={"F001": "Concise 1-line summary"},
                visual=models.VisualSpec(
                    kind="bar_chart",
                    title="真实数据对比",
                    bars=[{"label": "A", "value": 80, "display": "80%", "note": "实测"}],
                ),
            )
        ],
        text_facts=[tf_web, tf_xhs],
        metric_facts=[],
        connector_statuses=[models.ConnectorStatus("web_search", "ok", facts_count=1, api_calls=5, est_cost_rmb=0.14)],
        active_guidelines=[{"id": "G6", "rule": "INTERNAL_SECRET_GUIDELINE_RULE", "source": "feedback", "updated_at": "2026-12-02"}],
        evidence_url="https://mika.wang/ops-test/briefs/tok.html",
    )
    email_html = renderer.render_email_html(brief)
    ev_html = renderer.render_evidence_html(brief)

    # Zero cost / ops / guidelines / version / round / raw web text leakage on reader views
    for page in (email_html, ev_html):
        assert "估算成本" not in page
        assert "0.14" not in page
        assert "INTERNAL_SECRET_GUIDELINE_RULE" not in page
        assert "数据源连接器" not in page
        assert "VERY LONG RAW SEARCH ARTICLE BODY" not in page
        assert "20261202-04" not in page
        assert "R4" not in page
        assert "MVP" not in page
        assert "Profile" not in page
        assert "<script>alert(1)</script>" not in page

    assert "https://mika.wang/ops-test/briefs/tok.html#finding-1" in email_html
    assert "Concise 1-line summary" in ev_html
    assert "Real buyer comment" in ev_html
    assert "<details class=\"drawer\">" in ev_html
    assert "downloadCsv()" in ev_html


def test_three_tier_feedback_policy_and_signature_strip(tmp_path: Path):
    pdir = tmp_path / "demo"
    models.save_profile(pdir, _sample_profile())

    # 1. External sender -> quarantined
    res_ext = delivery.process_feedback(
        pdir, sender_email="Client <client@other.com>", feedback_text="Change everything", reply_id="r-ext"
    )
    assert res_ext["status"] == "quarantined_untrusted_sender"
    assert res_ext["profile_mutated"] is False

    # 2. Internal team member -> queued as suggestion, NOT auto-mutated
    res_team = delivery.process_feedback(
        pdir, sender_email="Planner <planner@example.com>", feedback_text="建议加看抖音话题", reply_id="r-team"
    )
    assert res_team["status"] == "queued_team_suggestion"
    assert res_team["profile_mutated"] is False
    assert len(models.load_memory(pdir)["team_suggestions"]) == 1

    # 3. Exmail/QQ Mail signature & quote stripping
    raw = (
        "1.&nbsp;改成三段叙事。\n2.&nbsp;加配图表。\n\n\nBest Regards,\nMika Wang\n——\nGM\n\n"
        "InsightBot<wyq@gmail.com> 在 2026年12月2日 周三 17:06 写道：\n旧正文"
    )
    assert delivery._strip_quoted_reply(raw) == "1. 改成三段叙事。\n2. 加配图表。"


def test_connector_registry_covers_watch_vendors_and_graceful_skip():
    from insightbot.adaptive_brief import connectors

    expected = {
        "web_search",
        "rss",
        "justone_xhs",
        "justone_douyin",
        "justone_wechat",
        "justone_bilibili",
        "justone_commerce",
        "qiangua",
        "tikhub_social",
        "rnote_xhs",
        "jzl_wechat",
    }
    assert expected.issubset(set(connectors.CONNECTOR_REGISTRY.keys()))

    # Key-gated Watch connectors skip gracefully without crashing when key is absent
    with patch("insightbot.adaptive_brief.connectors_ext.load_vendor_key", return_value=""):
        for cname in ("tikhub_social", "rnote_xhs", "jzl_wechat"):
            facts, metrics, st = connectors.CONNECTOR_REGISTRY[cname].collect(
                {"enabled": True, "keywords": ["test"]}, 1
            )
            assert facts == [] and metrics == []
            assert st.status == "skipped"
            assert "vendors.env" in st.note


def test_send_brief_email_sets_deduped_cc_header():
    sent_messages = []

    class _FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg):
            sent_messages.append(msg)

    fake_creds = {
        "smtp_host": "smtp.example.com",
        "smtp_port": 465,
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "user": "bot@example.com",
        "password": "secret",
    }
    with (
        patch.object(delivery, "_load_mail_creds", return_value=fake_creds),
        patch.object(delivery.smtplib, "SMTP_SSL", _FakeSMTP),
    ):
        mid = delivery.send_brief_email(
            recipient="owner@example.com",
            subject="【测试】Demo Brand · 市场与策略简报｜测试标题",
            plain_body="plain",
            html_body="<p>html</p>",
            cc=[
                "member1@example.com",
                "member2@example.com",
                "member3@example.com",
                "owner@example.com",
                "MEMBER1@EXAMPLE.COM",
            ],
            dry_run=False,
        )
    assert mid.startswith("<")
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    assert msg["To"] == "owner@example.com"
    assert msg["Cc"] == "member1@example.com, member2@example.com, member3@example.com"
    assert msg["Subject"].startswith("【测试】Demo Brand")


def test_adhoc_collect_only_writes_clean_evidence_and_isolates_ops(tmp_path: Path):
    from insightbot.adaptive_brief import adhoc

    sample_facts = [
        models.TextFact(
            fact_id="F001",
            connector="justone_xhs",
            source_name="小红书 · Tester",
            title="春季新品开箱体验",
            content="真实上手体验：包装升级，质感不错",
            content_level="full_body",
            url="https://www.xiaohongshu.com/explore/note1",
            published_at="2026-12-01",
            query="春季新品",
            metrics={"likes": 120, "comments": 15},
            comments=[{"author": "UserB", "content": "颜色很正", "likes": 8}],
        )
    ]
    sample_metrics = [
        models.MetricFact(
            metric_id="M001",
            connector="justone_xhs",
            title="小红书关键词声量",
            window="近 30 天",
            methodology="Deterministic stats",
            columns=["关键词", "首屏样本数"],
            rows=[{"关键词": "春季新品", "首屏样本数": 20}],
        )
    ]
    sample_statuses = [
        models.ConnectorStatus("justone_xhs", "ok", facts_count=1, metrics_count=1, api_calls=3, est_cost_rmb=0.45),
        models.ConnectorStatus("web_search", "failed", note="INTERNAL_TIMEOUT_DEBUG"),
    ]

    out_dir = tmp_path / "run1"
    with patch.object(adhoc, "collect_all", return_value=(sample_facts, sample_metrics, sample_statuses)):
        res = adhoc.run_adhoc(
            "品牌春季新品",
            keywords=["春季新品", "品牌快闪"],
            connectors=["web_search,justone_xhs"],
            out_dir=out_dir,
        )

    assert res["facts_collected"] == 1
    assert res["metrics_collected"] == 1
    assert res["synthesized"] is False
    assert (out_dir / "facts.json").is_file()
    assert (out_dir / "evidence.md").is_file()
    assert (out_dir / "run_log.json").is_file()
    assert not (out_dir / "brief.json").exists()

    ev_md = (out_dir / "evidence.md").read_text(encoding="utf-8")
    assert "品牌春季新品" in ev_md
    assert "小红书关键词声量" in ev_md
    assert "颜色很正" in ev_md
    # Ops cost & raw connector errors stay in run_log.json only
    assert "0.45" not in ev_md
    assert "INTERNAL_TIMEOUT_DEBUG" not in ev_md

    run_log = (out_dir / "run_log.json").read_text(encoding="utf-8")
    assert "0.45" in run_log
    assert "INTERNAL_TIMEOUT_DEBUG" in run_log


def test_adhoc_cli_with_synthesize_and_connectors_listing(tmp_path: Path, capsys):
    import json
    from insightbot.adaptive_brief import adhoc, cli

    assert cli.main(["connectors"]) == 0
    listed = json.loads(capsys.readouterr().out)
    names = {c["connector"] for c in listed["connectors"]}
    assert {"web_search", "justone_xhs", "tikhub_social", "rnote_xhs", "jzl_wechat"}.issubset(names)

    sample_facts = [
        models.TextFact(
            fact_id="F001",
            connector="web_search",
            source_name="News",
            title="Brand update",
            content="Verified public details",
            content_level="web_article",
            url="https://example.com/u1",
            published_at="2026-12-01",
            query="Brand",
        )
    ]
    sample_statuses = [models.ConnectorStatus("web_search", "ok", facts_count=1, api_calls=1, est_cost_rmb=0.005)]
    fake_llm_out = {
        "scope_line": "单次公开网页观察",
        "executive_summary": "简洁总判断",
        "delta_vs_previous": "首次单次分析",
        "findings": [
            {
                "source_subject": "Brand 公开动态",
                "headline": "关键变化标题",
                "claim_type": "signal",
                "what_happened": ["事实一", "事实二"],
                "highlight_mechanism": "机制说明",
                "brand_relevance": "影响说明",
                "boundary": "单源样本",
                "discussion_question": "下一步看什么？",
                "fact_ids": ["F001"],
                "source_takeaways": [{"fact_id": "F001", "one_liner": "核心事实摘要"}],
                "visual": {
                    "kind": "timeline_steps",
                    "title": "节点",
                    "subtitle": "",
                    "unit": "",
                    "bars": [],
                    "columns": [],
                    "rows": [],
                    "steps": [{"stage": "12月", "label": "发布", "detail": "公开上线"}],
                },
                "delta_note": "",
            }
        ],
    }

    out_dir = tmp_path / "synth_run"
    with (
        patch.object(adhoc, "collect_all", return_value=(sample_facts, [], sample_statuses)),
        patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_llm_out, {"cost": "¥0.01"})),
    ):
        rc = cli.main([
            "adhoc",
            "--topic",
            "Brand",
            "--connectors",
            "web_search",
            "--synthesize",
            "--out-dir",
            str(out_dir),
        ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["synthesized"] is True
    assert payload["finding_headlines"] == ["关键变化标题"]
    assert (out_dir / "brief.json").is_file()
    assert (out_dir / "brief.md").is_file()
    assert (out_dir / "evidence.html").is_file()


def test_standalone_llm_fallback_without_automationhub():
    import json
    from insightbot.adaptive_brief import _llm

    class _FakeResp:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._raw

    fake_api_resp = {
        "model": "deepseek-v4.1-flash-1017",
        "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": "0.001"},
    }
    with (
        patch.object(_llm, "_load_hub_llm", return_value=None),
        patch.object(_llm, "_load_api_key", return_value="dummy-key"),
        patch.object(_llm.urllib.request, "urlopen", return_value=_FakeResp(fake_api_resp)),
    ):
        parsed, meta = _llm.call_json("hi", {"type": "object"})
    assert parsed == {"ok": True}
    assert meta["backend"] == "standalone_dmx"


def test_social_fetch_defaults_skip_dmxapi_and_resolve_aliases(tmp_path: Path, capsys):
    import json
    from insightbot.adaptive_brief import adhoc

    # Default connectors exclude web_search (zero DMXAPI by default)
    default_profile = adhoc.build_adhoc_profile("测试品牌")
    assert list(default_profile["connectors"].keys()) == [
        "justone_xhs",
        "justone_douyin",
        "justone_wechat",
    ]
    assert "web_search" not in default_profile["connectors"]

    # Opt-in --with-web appends web_search
    with_web = adhoc.build_adhoc_profile("测试品牌", include_web=True)
    assert list(with_web["connectors"].keys()) == [
        "justone_xhs",
        "justone_douyin",
        "justone_wechat",
        "web_search",
    ]

    # Short aliases normalize and deduplicate
    assert adhoc.resolve_connector_names(["xhs,douyin,commerce,bili,jzl,rnote,tikhub,xhs"]) == [
        "justone_xhs",
        "justone_douyin",
        "justone_commerce",
        "justone_bilibili",
        "jzl_wechat",
        "rnote_xhs",
        "tikhub_social",
    ]

    # `social-fetch status` prints alias + connector readiness with zero API calls
    assert adhoc.social_fetch_main(["status"]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    aliases = {row["alias"]: row["connector"] for row in status_payload["connectors"]}
    assert aliases["xhs"] == "justone_xhs"
    assert aliases["commerce"] == "justone_commerce"

    # End-to-end `social-fetch` CLI invocation with short flags
    captured_profiles: list[dict] = []

    def _fake_collect(profile, exclude_urls=None):
        captured_profiles.append(profile)
        return (
            [
                models.TextFact(
                    fact_id="F001",
                    connector="justone_xhs",
                    source_name="小红书 · Demo",
                    title="实测笔记",
                    content="真实反馈内容",
                    content_level="full_body",
                    url="https://www.xiaohongshu.com/explore/demo1",
                    published_at="2026-12-04",
                    query="关键词1",
                )
            ],
            [],
            [models.ConnectorStatus("justone_xhs", "ok", facts_count=1, api_calls=1, est_cost_rmb=0.15)],
        )

    out_dir = tmp_path / "social_fetch_run"
    with patch.object(adhoc, "collect_all", side_effect=_fake_collect):
        rc = adhoc.social_fetch_main([
            "测试品牌",
            "-k",
            "关键词1,关键词2",
            "-p",
            "xhs,commerce",
            "-n",
            "1",
            "-o",
            str(out_dir),
        ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["synthesized"] is False
    assert out["facts_collected"] == 1
    assert list(captured_profiles[0]["connectors"].keys()) == ["justone_xhs", "justone_commerce"]
    assert (out_dir / "facts.json").is_file()
    assert (out_dir / "evidence.md").is_file()
    assert not (out_dir / "brief.json").exists()


def test_social_fetch_commerce_split_dry_run_budget_and_filters(capsys):
    import json
    from insightbot.adaptive_brief import adhoc, social_fetch

    # `-p jd` only enables JD, `-p taobao` only enables Taobao
    jd_prof = adhoc.build_adhoc_profile("手机", connectors=["jd"])
    assert jd_prof["connectors"]["justone_commerce"]["platforms"] == ["jd"]
    tb_prof = adhoc.build_adhoc_profile("手机", connectors=["taobao"])
    assert tb_prof["connectors"]["justone_commerce"]["platforms"] == ["taobao"]
    both_prof = adhoc.build_adhoc_profile("手机", connectors=["commerce"])
    assert both_prof["connectors"]["justone_commerce"]["platforms"] == ["jd", "taobao"]

    # New domestic + overseas aliases resolve cleanly
    assert adhoc.resolve_connector_names(["weibo,zhihu,tiktok,youtube,reddit,x,ig"]) == [
        "justone_weibo",
        "justone_zhihu",
        "justone_tiktok",
        "justone_youtube",
        "justone_reddit",
        "justone_twitter",
        "justone_instagram",
    ]

    # `--dry-run` returns deterministic cost estimate without invoking collect_all
    with patch.object(adhoc, "collect_all", side_effect=AssertionError("must not call network on dry-run")):
        rc = social_fetch.main([
            "search",
            "咖啡",
            "-k",
            "瑞幸,库迪",
            "-p",
            "xhs,jzl",
            "--no-detail",
            "--skip-volume",
            "--dry-run",
        ])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    # 2 xhs search (0.30) + 2 jzl search (0.04) = 0.34
    assert dry["est_max_cost_cny"] == 0.34

    # `--max-budget` aborts before network call when exceeded
    with patch.object(adhoc, "collect_all", side_effect=AssertionError("must not exceed budget")):
        try:
            adhoc.run_adhoc("咖啡", keywords=["瑞幸", "库迪"], connectors=["wechat"], max_budget=0.50)
            assert False, "expected ValueError on budget exceed"
        except ValueError as exc:
            assert "max-budget" in str(exc)


def test_social_fetch_toolbox_item_account_raw_catalog_guide(tmp_path: Path, capsys):
    import json
    from insightbot.adaptive_brief import social_fetch

    # Guide & offline catalog
    assert social_fetch.main(["guide"]) == 0
    guide_out = capsys.readouterr().out
    assert "social-fetch" in guide_out and "--dry-run" in guide_out and "jzl" in guide_out

    assert social_fetch.main(["catalog", "--vendor", "jzl"]) == 0
    cat_out = json.loads(capsys.readouterr().out)
    assert cat_out["count"] >= 4
    assert all(r["vendor"] == "jzl" for r in cat_out["endpoints"])

    # URL auto-detection
    assert social_fetch.detect_item_target("https://www.xiaohongshu.com/explore/697c0eee000000000a03c308") == (
        "xhs",
        "697c0eee000000000a03c308",
    )
    assert social_fetch.detect_item_target("https://www.douyin.com/video/7428906452091145483") == (
        "douyin",
        "7428906452091145483",
    )
    assert social_fetch.detect_item_target("https://www.bilibili.com/video/BV1xx411c7mD") == ("bili", "BV1xx411c7mD")
    assert social_fetch.detect_item_target("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == ("youtube", "dQw4w9WgXcQ")

    # `item` dry-run & mocked live execution
    assert social_fetch.main(["item", "https://www.xiaohongshu.com/explore/697c0eee000000000a03c308", "--dry-run"]) == 0
    item_dry = json.loads(capsys.readouterr().out)
    assert item_dry["dry_run"] is True and item_dry["est_max_cost_cny"] == 0.3

    item_dir = tmp_path / "item_out"
    fake_detail = {"code": 0, "data": [{"note_list": [{"title": "测评全文", "desc": "完整正文内容", "liked_count": 88}]}]}
    fake_cmts = {"code": 0, "data": {"comments": [{"content": "很实用", "like_count": 5, "user": {"nickname": "小王"}}]}}
    with patch.object(social_fetch, "call_vendor_raw", side_effect=[(fake_detail, 0.15), (fake_cmts, 0.15)]):
        rc = social_fetch.main(["item", "https://www.xiaohongshu.com/explore/697c0eee000000000a03c308", "-o", str(item_dir)])
    assert rc == 0
    item_res = json.loads(capsys.readouterr().out)
    assert item_res["facts_collected"] == 1
    assert "完整正文内容" in (item_dir / "evidence.md").read_text(encoding="utf-8")
    assert "很实用" in (item_dir / "evidence.md").read_text(encoding="utf-8")

    # `account` mocked live execution
    acct_dir = tmp_path / "acct_out"
    fake_prof = {"code": 0, "data": {"nickname": "Demo官方", "fans": 12000}}
    fake_posts = {"code": 0, "data": {"notes": [{"title": "官号首条", "desc": "新品发布"}]}}
    with patch.object(social_fetch, "call_vendor_raw", side_effect=[(fake_prof, 0.15), (fake_posts, 0.15)]):
        rc = social_fetch.main(["account", "uid123", "-p", "xhs", "-o", str(acct_dir)])
    assert rc == 0
    acct_res = json.loads(capsys.readouterr().out)
    assert acct_res["facts_collected"] == 2
    assert (acct_dir / "evidence.md").is_file()

    # `raw` dry-run & mocked execution
    raw_dir = tmp_path / "raw_out"
    assert social_fetch.main(["raw", "justone", "/api/weibo/hot-search/v1", "--dry-run"]) == 0
    raw_dry = json.loads(capsys.readouterr().out)
    assert raw_dry["dry_run"] is True and raw_dry["est_max_cost_cny"] == 0.1
    with patch.object(social_fetch, "call_vendor_raw", return_value=({"code": 0, "data": [{"word": "热搜1"}]}, 0.10)):
        rc = social_fetch.main(["raw", "justone", "/api/weibo/hot-search/v1", "-o", str(raw_dir)])
    assert rc == 0
    assert (raw_dir / "raw.json").is_file() and (raw_dir / "run_log.json").is_file()


def test_publish_evidence_page_local_mode_atomic_write(tmp_path: Path):
    status_env = tmp_path / "status-push.env"
    local_root = tmp_path / "automation-status"
    status_env.write_text(
        "\n".join(
            [
                "STATUS_PUSH_MODE=local",
                f"STATUS_PUSH_LOCAL_DIR={local_root}",
                "STATUS_PUSH_PATH=/ops-test-path",
                "BRIEF_PUBLIC_ORIGIN=https://mika.wang",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen_urls: list[str] = []

    def _fake_urlopen(req, timeout=15):
        seen_urls.append(req.full_url)
        return _FakeResp()

    with (
        patch.object(delivery, "STATUS_PUSH_ENV", status_env),
        patch.object(delivery.subprocess, "run", side_effect=AssertionError("local mode must not invoke ssh")),
        patch.object(delivery.urllib.request, "urlopen", side_effect=_fake_urlopen),
    ):
        url, tok = delivery.publish_evidence_page("<html>ok</html>", token="sunlife-20261214-abc")

    assert tok == "sunlife-20261214-abc"
    assert url == "https://mika.wang/ops-test-path/briefs/sunlife-20261214-abc.html"
    assert seen_urls == [url]
    written = local_root / "briefs" / "sunlife-20261214-abc.html"
    assert written.is_file()
    assert written.read_text(encoding="utf-8") == "<html>ok</html>"


def test_mail_creds_explicit_hosts_and_bounded_imap_poll(tmp_path: Path):
    # 1. mailer.env without explicit SMTP/IMAP hosts must fail loudly (never silently hit blocked Gmail)
    bad_env = tmp_path / "bad_mailer.env"
    bad_env.write_text("MAILER_USER=bot@foxmail.com\nMAILER_PASSWORD=secret\n", encoding="utf-8")
    with patch.object(delivery, "MAILER_ENV", bad_env), patch.dict("os.environ", {}, clear=False):
        try:
            delivery._load_mail_creds()
            assert False, "expected RuntimeError when MAILER_SMTP_HOST/IMAP_HOST missing"
        except RuntimeError as exc:
            assert "MAILER_SMTP_HOST" in str(exc)

    # 2. Valid Foxmail mailer.env loads cleanly and infers foxmail.com Message-ID domain
    good_env = tmp_path / "mailer.env"
    good_env.write_text(
        "\n".join(
            [
                "MAILER_USER=wyq030303@foxmail.com",
                "MAILER_PASSWORD=authcode",
                "MAILER_SMTP_HOST=smtp.qq.com",
                "MAILER_SMTP_PORT=465",
                "MAILER_IMAP_HOST=imap.qq.com",
                "MAILER_IMAP_PORT=993",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with patch.object(delivery, "MAILER_ENV", good_env):
        creds = delivery._load_mail_creds()
    assert creds["smtp_host"] == "smtp.qq.com"
    assert creds["imap_host"] == "imap.qq.com"
    assert creds["message_id_domain"] == "foxmail.com"

    # 3. Bounded IMAP SINCE search + header peek only fetches full body for matched edition reply
    pdir = tmp_path / "sunlife"
    prof = _sample_profile()
    prof["editions"] = {
        "monthly_xhs": {
            "subject_prefix": "Sun Life · 小红书月度专题",
            "connectors_only": ["web_search", "justone_xhs"],
        }
    }
    models.save_profile(pdir, prof)

    search_calls: list[tuple] = []
    fetch_calls: list[tuple[bytes, str]] = []

    raw_unmatched_hdr = (
        b"Message-ID: <noise@other.com>\r\n"
        b"From: newsletter@other.com\r\n"
        b"Subject: Unrelated Promo\r\n\r\n"
    )
    raw_matched_hdr = (
        "Message-ID: <reply-1@example.com>\r\n"
        "From: Planner <planner@example.com>\r\n"
        "Subject: Re: Sun Life · 小红书月度专题｜核心观点\r\n\r\n"
    ).encode("utf-8")
    raw_matched_full = (
        "Message-ID: <reply-1@example.com>\r\n"
        "From: Planner <planner@example.com>\r\n"
        "Subject: Re: Sun Life · 小红书月度专题｜核心观点\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "建议下月加看大湾区高净值教育金话题。\r\n"
    ).encode("utf-8")

    class _FakeIMAP:
        def __init__(self, host, port, timeout=20):
            self.host = host
            self.port = port

        def login(self, user, pw):
            return "OK", [b"logged in"]

        def select(self, mailbox, readonly=True):
            return "OK", [b"500"]

        def search(self, charset, *criteria):
            search_calls.append(criteria)
            assert "ALL" not in criteria
            return "OK", [b"498 499"]

        def fetch(self, num, spec):
            fetch_calls.append((num, spec))
            if "HEADER.FIELDS" in spec:
                return "OK", [(b"hdr", raw_matched_hdr if num == b"499" else raw_unmatched_hdr)]
            return "OK", [(b"body", raw_matched_full)]

        def logout(self):
            return "BYE", [b""]

    with (
        patch.object(delivery, "_load_mail_creds", return_value=creds),
        patch.object(delivery.imaplib, "IMAP4_SSL", _FakeIMAP),
    ):
        res = delivery.poll_imap_replies(pdir, lookback_days=14)

    assert res["status"] == "ok"
    assert res["scanned"] == 2
    assert res["matched"] == 1
    assert search_calls and search_calls[0][0] == "SINCE"
    # Unmatched email (498) must NOT trigger full body fetch
    assert (b"498", "(BODY.PEEK[])") not in fetch_calls
    assert (b"499", "(BODY.PEEK[])") in fetch_calls
    assert res["results"][0]["status"] == "queued_team_suggestion"


def test_edition_auto_schedule_and_paid_connector_isolation():
    import datetime as dt

    prof = _sample_profile()
    prof["default_edition"] = "daily"
    prof["schedule"] = {
        "default_edition": "daily",
        "monthly_first_monday_edition": "monthly_xhs",
    }
    prof["collection"] = {
        "mode": "local",
        "mcp": {"url": "http://127.0.0.1:8765/social-fetch-mcp/mcp", "token_env": "SUNLIFE_MCP_TOKEN"},
    }
    prof["editions"] = {
        "daily": {
            "edition_title": "市场与策略简报",
            "subject_prefix": "Sun Life · 市场与策略简报",
            "window_label": "近 14 天公开行业与竞品动态",
            "collection_mode": "local",
            "connectors_only": ["web_search"],
        },
        "monthly_xhs": {
            "edition_title": "小红书月度专题",
            "subject_prefix": "Sun Life · 小红书月度专题",
            "window_label": "近 30 天小红书真实用户讨论与行业对照",
            "collection_mode": "mcp",
            "connectors_only": ["web_search", "justone_xhs"],
            "edition_focus": "月度小红书专题",
        },
    }

    # 2027-01-04 is 1st Monday -> monthly_xhs replaces daily
    eff_mon, meta_mon = models.resolve_edition_profile(prof, "auto", today=dt.date(2027, 1, 4))
    assert meta_mon["edition"] == "monthly_xhs"
    assert meta_mon["edition_title"] == "小红书月度专题"
    assert eff_mon["collection"]["mode"] == "mcp"
    assert eff_mon["connectors"]["web_search"]["enabled"] is True
    assert eff_mon["connectors"]["justone_xhs"]["enabled"] is True
    assert eff_mon["delivery"]["subject_prefix"] == "Sun Life · 小红书月度专题"

    # 2027-01-05 (Tuesday) and 2027-01-11 (2nd Monday) -> daily free edition only
    for d in (dt.date(2027, 1, 5), dt.date(2027, 1, 11)):
        eff_day, meta_day = models.resolve_edition_profile(prof, "auto", today=d)
        assert meta_day["edition"] == "daily"
        assert eff_day["collection"]["mode"] == "local"
        assert eff_day["connectors"]["web_search"]["enabled"] is True
        assert eff_day["connectors"]["justone_xhs"]["enabled"] is False
        assert eff_day["delivery"]["subject_prefix"] == "Sun Life · 市场与策略简报"

    # Original profile dict must remain untouched
    assert prof["connectors"]["justone_xhs"]["enabled"] is True

    # Renderer displays human edition title and never exposes internal edition key
    brief = models.BriefPackage(
        project_id="demo",
        display_name="Demo Brand",
        issue_id="20270104-r1",
        round_label="R1",
        generated_at="2027-01-04T10:30:00+08:00",
        window_label="近 30 天",
        scope_line="小红书真实用户观察",
        profile_rev="20270104-01",
        adjustment_banner="",
        executive_summary="总判断",
        delta_vs_previous="新视角",
        findings=[],
        text_facts=[],
        metric_facts=[],
        connector_statuses=[],
        active_guidelines=[],
        edition="monthly_xhs",
        edition_title="小红书月度专题",
    )
    html_mail = renderer.render_email_html(brief)
    html_ev = renderer.render_evidence_html(brief)
    assert "小红书月度专题" in html_mail and "小红书月度专题" in html_ev
    assert "monthly_xhs" not in html_mail and "monthly_xhs" not in html_ev


def test_runner_idempotency_feedback_and_failure_owner_only(tmp_path: Path):
    import datetime as dt
    from insightbot.adaptive_brief import runner

    state_root = tmp_path / "projects"
    pdir = state_root / "sunlife"
    prof = _sample_profile()
    prof["project_id"] = "sunlife"
    prof["display_name"] = "Sun Life 香港永明金融"
    prof["delivery"]["cc"] = ["annie@example.com", "tina@example.com"]
    prof["schedule"] = {"default_edition": "daily", "monthly_first_monday_edition": "monthly_xhs"}
    prof["editions"] = {
        "daily": {"connectors_only": ["web_search"], "collection_mode": "local"},
        "monthly_xhs": {"connectors_only": ["web_search", "justone_xhs"], "collection_mode": "mcp"},
    }
    models.save_profile(pdir, prof)
    mem = models.load_memory(pdir)
    mem["team_suggestions"].append({"sender": "planner@example.com", "text": "建议增加教育金讨论"})
    models.save_memory(pdir, mem)

    owner_alerts: list[dict] = []

    def _fake_owner_notify(**kwargs):
        owner_alerts.append(kwargs)
        return "<alert-1@foxmail.com>"

    fake_run_res = {
        "issue_id": "20270104-r1-ab12",
        "edition": "monthly_xhs",
        "profile_rev": "20261202-01",
        "subject": "Sun Life · 小红书月度专题｜标题",
        "recipient": "owner@example.com",
        "cc": ["annie@example.com", "tina@example.com"],
        "evidence_url": "https://mika.wang/ops-test/briefs/tok.html",
        "findings_count": 2,
        "facts_collected": 8,
        "metrics_collected": 1,
        "connector_statuses": [],
        "llm_meta": {"cost": "¥0.01"},
        "poll_summary": {
            "matched": 1,
            "results": [{"status": "queued_team_suggestion", "sender": "planner@example.com"}],
        },
    }

    first_monday = dt.date(2027, 1, 4)
    with (
        patch.object(runner.brief_cli, "run_issue", return_value=fake_run_res) as mock_run,
        patch.object(runner.brief_delivery, "send_owner_notification", side_effect=_fake_owner_notify),
    ):
        r1 = runner.run_scheduled_project("sunlife", edition="auto", state_root=state_root, today=first_monday)
        # Same-day second invocation (even if explicitly daily) must skip cleanly
        r2 = runner.run_scheduled_project("sunlife", edition="daily", state_root=state_root, today=first_monday)

    assert r1["status"] == "verified"
    assert r1["edition"] == "monthly_xhs"
    assert r1["feedback_notified_owner"] is True
    assert r2["status"] == "skipped_existing_run"
    assert r2["existing_edition"] == "monthly_xhs"
    assert mock_run.call_count == 1
    assert len(owner_alerts) == 1
    assert owner_alerts[0]["recipient"] == "owner@example.com"
    assert "cc" not in owner_alerts[0]

    # Failure on next day alerts ONLY owner (never CC team)
    owner_alerts.clear()
    next_day = dt.date(2027, 1, 5)
    with (
        patch.object(runner.brief_cli, "run_issue", side_effect=RuntimeError("DMXAPI timeout")),
        patch.object(runner.brief_delivery, "send_owner_notification", side_effect=_fake_owner_notify),
    ):
        r_fail = runner.run_scheduled_project("sunlife", edition="auto", state_root=state_root, today=next_day)

    assert r_fail["status"] == "failed"
    assert r_fail["edition"] == "daily"
    assert len(owner_alerts) == 1
    assert owner_alerts[0]["recipient"] == "owner@example.com"
    assert "未抄送团队" in owner_alerts[0]["subject"]
    assert "DMXAPI timeout" in owner_alerts[0]["body_text"]


def test_podcast_rss_shownotes_filter_and_three_section_compact_render():
    import datetime as dt
    from insightbot.adaptive_brief import connectors_ext

    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    fresh_pub = today.strftime("%a, %d %b %Y 07:00:00 +0800")
    stale_pub = (today - dt.timedelta(days=45)).strftime("%a, %d %b %Y 07:00:00 +0800")

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>不太保险</title>
    <item>
      <title>EP125 大雁养老：家庭财富与养老规划</title>
      <link>https://example.com/ep125</link>
      <pubDate>{fresh_pub}</pubDate>
      <description>简短摘要</description>
      <content:encoded><![CDATA[<p>00:10 家庭养老三阶段与保险配置边界；08:30 中产家庭的真实焦虑。</p>]]></content:encoded>
    </item>
    <item>
      <title>EP124 明星八卦与闲聊</title>
      <link>https://example.com/ep124</link>
      <pubDate>{fresh_pub}</pubDate>
      <description>完全无关的话题</description>
    </item>
    <item>
      <title>EP100 很久以前的养老话题</title>
      <link>https://example.com/ep100</link>
      <pubDate>{stale_pub}</pubDate>
      <description>超过时效窗口的养老讨论</description>
    </item>
  </channel>
</rss>""".encode("utf-8")

    class _FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return rss_xml

    conn = connectors_ext.RssConnector()
    with patch.object(connectors_ext.urllib.request, "urlopen", return_value=_FakeResp()):
        facts, _, st = conn.collect(
            {
                "enabled": True,
                "max_age_days": 21,
                "feeds": [
                    {"name": "不太保险", "url": "https://proxy.wavpub.com/noninsurance.xml", "kind": "podcast", "keywords": ["养老", "保险"]},
                ],
            },
            1,
        )
    assert st.status == "ok"
    assert len(facts) == 1
    assert facts[0].source_name == "播客 · 《不太保险》"
    assert facts[0].content_level == "podcast_shownotes"
    assert "00:10 家庭养老三阶段" in facts[0].content

    # Test 3-section cap (2 per section) + visual='none' + compact email grouping
    prof = _sample_profile()
    prof["procedural"]["max_findings"] = 6
    prof["procedural"]["sections"] = [
        {"name": "🏛️ 竞品与行业动态", "max_items": 2, "focus": "竞品动作"},
        {"name": "🎙️ 人群与播客原声", "max_items": 2, "focus": "播客与家庭需求"},
        {"name": "🎯 永明机会与选题", "max_items": 2, "focus": "可落地机会"},
    ]

    def _mk_finding(sec: str, hl: str, vis_kind: str = "none"):
        return {
            "section": sec,
            "source_subject": "不太保险播客",
            "headline": hl,
            "claim_type": "audience",
            "what_happened": ["养老规划需拆成三阶段应对"],
            "highlight_mechanism": "场景切分降低抽象感",
            "brand_relevance": "永明可做家庭养老时间线内容",
            "boundary": "单集对谈",
            "discussion_question": "如何切入中产家庭？",
            "fact_ids": ["F001"],
            "source_takeaways": [{"fact_id": "F001", "one_liner": "养老三阶段拆解"}],
            "visual": {"kind": vis_kind, "title": "", "subtitle": "", "unit": "", "bars": [], "columns": [], "rows": [], "steps": []},
            "delta_note": "",
        }

    # Return 3 items in same section -> 3rd must be capped out deterministically
    fake_llm_out = {
        "scope_line": "公开行业与播客观察",
        "executive_summary": "本期聚焦养老规划与品牌动作。",
        "delta_vs_previous": "新增播客原声视角。",
        "findings": [
            _mk_finding("🏛️ 竞品与行业动态", "竞品动态一"),
            _mk_finding("🎙️ 人群与播客原声", "播客洞察一"),
            _mk_finding("🎙️ 人群与播客原声", "播客洞察二"),
            _mk_finding("🎙️ 人群与播客原声", "播客洞察三（超单栏上限应丢弃）"),
            _mk_finding("🎯 永明机会与选题", "永明机会一"),
        ],
    }
    with patch.object(synthesizer.dmx_llm, "call_json", return_value=(fake_llm_out, {"cost": "¥0.02"})):
        brief = synthesizer.synthesize_brief(
            prof, [], facts, [], [st],
            issue_id="20261215-r14", round_label="R14", window_label="近14天",
        )
    assert len(brief.findings) == 4
    assert all("超单栏上限" not in f.headline for f in brief.findings)
    assert all(f.visual is None for f in brief.findings)

    brief.evidence_url = "https://mika.wang/ops-test/briefs/t.html"
    mail_html = renderer.render_email_html(brief)
    ev_html = renderer.render_evidence_html(brief)
    assert "🏛️ 竞品与行业动态" in mail_html and "🎙️ 人群与播客原声" in mail_html and "🎯 永明机会与选题" in mail_html
    assert "深度拆解与原声 →" in mail_html
    assert "播客 Shownotes" in ev_html and "00:10 家庭养老三阶段" in ev_html
