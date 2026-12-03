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
