"""Comprehensive unit and API tests for Multi-Tenant Content Studio (Phase 2B)."""

from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
from typing import Any
import zipfile

from fastapi.testclient import TestClient
import pytest

from insightbot.content_studio.auth import (
    CSRF_HEADER_NAME,
    LoginRateLimiter,
    SESSION_COOKIE_NAME,
    StudioAuditLogger,
    StudioSessionManager,
    StudioUserStore,
    can_access_tenant,
)
from insightbot.content_studio.app import create_app
from insightbot.content_studio.cli import main as cli_main
from insightbot.content_studio.kb_loader import (
    build_external_brief_zip,
    build_workflow_kb_context,
    claim_seed,
    extract_column_demos,
    get_kb_status,
    load_deep_sources,
    load_seeds,
)
from insightbot.content_studio.linters import get_linter, lint_sunlife
from insightbot.content_studio.tenants import TenantConfig, TenantRegistry
from insightbot.content_studio.workflows import (
    DASHSCOPE_CHAT_ENDPOINT,
    WorkflowEngine,
    _extract_revised_draft,
    _parse_angles,
    _parse_note_structure,
    call_studio_llm,
    stream_studio_llm,
)


# =====================================================================
# 1. Deterministic 17-Rule Sun Life Linter (L01-L17 + Exemptions)
# =====================================================================


class TestSunLifeLinter:
    def test_clean_copy_passes_green(self) -> None:
        text = (
            "永明金融集团 1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多），"
            "香港永明自 1892 年扎根香港逾 130 年（2027 年将迎来入港 135 周年）。"
            "2026 年 3 月，香港永明金融有限公司获标普全球评级由 AA- 上调至 AA（展望稳定）。"
            "在家庭财富刊物《家业有明方》中，我们建议第一步先厘清保证利益与非保证分红的边界，"
            "确保最近三年的现金流安排稳健从容。Making life brighter"
        )
        rep = lint_sunlife(text, reference_date=dt.date(2026, 12, 17))
        assert rep.verdict == "GREEN", rep.to_dict()
        assert rep.findings == ()
        assert rep.summary["blocked"] is False
        assert rep.elapsed_ms < 25.0

    def test_l01_red_absolutes_and_exemptions(self) -> None:
        # Positive triggers
        bad = "这款方案稳赚不赔、零风险、保本保息，历史增长第一，绝对是全港第一的顶尖选择，保证收益。"
        rep = lint_sunlife(bad)
        assert rep.verdict == "RED"
        l01_red = [f for f in rep.findings if f.rule_id == "L01_BANNED_ABS"]
        matched_set = {f.matched for f in l01_red}
        assert {"稳赚", "零风险", "保本保息", "第一", "绝对", "全港第一", "顶尖", "保证"} <= matched_set

        # Exemptions: 非保证 / 保证与非保证 / 保证利益 / 保证现金价值 + all 8 ordinals
        good = (
            "第一步先看保证与非保证结构，第一时间核对保证利益与保证现金价值，确认分红属非保证。"
            "这是第一次梳理家庭资产的第一笔预算，第一眼看清第一屏重点，第一刀先切风险，整理第一份清单。"
        )
        rep_ok = lint_sunlife(good)
        assert not [f for f in rep_ok.findings if f.rule_id == "L01_BANNED_ABS"], rep_ok.to_dict()

    def test_l01_yellow_adverbial_zui_and_exemptions(self) -> None:
        warn = "很多家庭最难判断的是资产节奏，也最怕沟通陷入僵局，父母最关心下一代的准备。"
        rep = lint_sunlife(warn)
        assert rep.verdict == "YELLOW"
        rules = [f.rule_id for f in rep.findings]
        assert rules.count("L01_YELLOW_ADVERBIAL_ZUI") == 3

        exempt = "最近我们观察到，最初的想法在最先启动规划后，最少需要三轮沟通，最后形成最终框架。"
        rep_ok = lint_sunlife(exempt)
        assert not [f for f in rep_ok.findings if f.rule_id == "L01_YELLOW_ADVERBIAL_ZUI"], rep_ok.to_dict()

    def test_l02_fact_1892_canada(self) -> None:
        rep = lint_sunlife("永明 1892 年始于加拿大，是一间跨国人寿保险公司。")
        assert rep.verdict == "RED"
        assert any(f.rule_id == "L02_FACT_1892_CANADA" for f in rep.findings)

        # Wrong founding city: Toronto instead of Montreal -> RED
        for wrong in (
            "永明金融集团 1865 年创立于加拿大多伦多。",
            "永明 1865 年始于多伦多，服务全球家庭。",
            "1865 加拿大多伦多创立的百年保险机构。",
        ):
            rep_tor = lint_sunlife(wrong)
            assert rep_tor.verdict == "RED", wrong
            assert any(f.rule_id == "L02_FACT_1892_CANADA" for f in rep_tor.findings), wrong
            assert any("蒙特利尔" in f.fix_hint for f in rep_tor.findings)

        # Correct Montreal founding + Toronto global HQ -> PASS
        for ok in (
            "永明金融集团 1865 年创立于加拿大蒙特利尔，现全球总部位于多伦多；1892 年扎根香港逾 130 年。",
            "集团 1865 年创立于加拿大蒙特利尔（全球总部落户多伦多），1892 年扎根香港。",
        ):
            rep_ok = lint_sunlife(ok)
            assert not any(f.rule_id == "L02_FACT_1892_CANADA" for f in rep_ok.findings), rep_ok.to_dict()

    def test_l03_deprecated_terms_and_meta_exemption(self) -> None:
        rep = lint_sunlife("欢迎来到永明会客厅，本期家有明方栏目由 Sun Life Financial 呈现。")
        assert rep.verdict == "RED"
        l03 = [f.matched for f in rep.findings if f.rule_id == "L03_DEPRECATED_TERMS"]
        assert len(l03) == 3

        # Meta rule discussion is exempted
        meta_rep = lint_sunlife("注意：已停用「会客厅」与「旗舰店」，统一替换为「家庭财富刊物」。")
        assert not [f for f in meta_rep.findings if f.rule_id == "L03_DEPRECATED_TERMS"]

    def test_l04_dividend_non_guaranteed(self) -> None:
        rep_bad = lint_sunlife("查看历年分红实现率与终期红利，有助于理解长期运作逻辑。")
        assert rep_bad.verdict == "RED"
        assert any(f.rule_id == "L04_DIVIDEND_NON_GUARANTEED" for f in rep_bad.findings)

        rep_ok = lint_sunlife("查看历年分红实现率有助于理解长期逻辑。注：分红属非保证利益。")
        assert not any(f.rule_id == "L04_DIVIDEND_NON_GUARANTEED" for f in rep_ok.findings)

    def test_l05_asia_denominator_and_china_misattribution(self) -> None:
        rep_missing = lint_sunlife("永明亚洲调研显示，52% 的受访者担忧家族财富延续。")
        assert rep_missing.verdict == "RED"
        assert any(f.rule_id == "L05_ASIA_DENOMINATOR" for f in rep_missing.findings)

        rep_mis = lint_sunlife("中国父母中有 52% 担忧延续问题（注：调研覆盖亚洲六地，不含中国内地）。")
        assert rep_mis.verdict == "RED"
        assert any(f.rule_id == "L05_ASIA_DENOMINATOR" for f in rep_mis.findings)

        rep_ok = lint_sunlife("永明亚洲调研显示，有延续担忧子组中 52% 希望尽早沟通（覆盖亚洲六地，不含中国内地）。")
        assert not any(f.rule_id == "L05_ASIA_DENOMINATOR" for f in rep_ok.findings)

    def test_l06_eileen_gu_expired_and_endorsement(self) -> None:
        rep_expired = lint_sunlife("活动回顾：谷爱凌分享长期主义。", reference_date=dt.date(2026, 12, 17))
        assert rep_expired.verdict == "RED"
        assert any(f.rule_id == "L06_EILEEN_GU" for f in rep_expired.findings)

        rep_endorse = lint_sunlife("品牌代言人 Eileen Gu 亮相现场。", reference_date=dt.date(2026, 11, 20))
        assert rep_endorse.verdict == "RED"
        assert any(f.rule_id == "L06_EILEEN_GU" for f in rep_endorse.findings)

    def test_l07_claim_pii_and_timing(self) -> None:
        rep_pii = lint_sunlife("近期一宗理赔案例中，39岁上海科技高管王先生顺利完成核赔。")
        assert rep_pii.verdict == "RED"
        assert any(f.rule_id == "L07_CLAIM_PII_TIMING" for f in rep_pii.findings)

        rep_timing = lint_sunlife("提交完整理赔资料后可实现 3 天快速到账，必然获赔。")
        assert rep_timing.verdict == "RED"
        assert any(f.rule_id == "L07_CLAIM_PII_TIMING" for f in rep_timing.findings)

        rep_clean = lint_sunlife("理赔流程通常包含递交申请、材料审核与结果通知等节点，实际理赔以保单条款为准。")
        assert not any(f.rule_id == "L07_CLAIM_PII_TIMING" for f in rep_clean.findings)

    def test_l08_brand_mechanics_and_exemptions(self) -> None:
        bad = "Making life brighter! We help every client. 标普评级 AA-，扎根香港逾 135 年，字体用 Agenda 和 Giovanni。"
        rep = lint_sunlife(bad, reference_date=dt.date(2026, 12, 17))
        l08 = [f for f in rep.findings if f.rule_id == "L08_BRAND_MECHANICS"]
        assert rep.verdict == "YELLOW"
        assert len(l08) >= 5

        good_clean = (
            "Making life brighter — We serve every Client. "
            "香港永明金融有限公司获标普全球评级由 AA- 上调至 AA，逾 135 年。"
        )
        rep_after = lint_sunlife(good_clean, reference_date=dt.date(2027, 2, 22))
        assert not [f for f in rep_after.findings if f.rule_id == "L08_BRAND_MECHANICS"], rep_after.to_dict()

        # S&P AA without HK entity -> YELLOW; with 香港永明金融有限公司 / Sun Life Hong Kong -> PASS
        rep_missing_entity = lint_sunlife("2026 年 3 月获标普全球评级 AA（展望稳定）。")
        assert rep_missing_entity.verdict == "YELLOW"
        assert any(
            f.rule_id == "L08_BRAND_MECHANICS" and "香港永明金融有限公司" in f.fix_hint
            for f in rep_missing_entity.findings
        )

        rep_with_cn_entity = lint_sunlife("香港永明金融有限公司获标普全球评级 AA（展望稳定）。")
        assert not [f for f in rep_with_cn_entity.findings if f.rule_id == "L08_BRAND_MECHANICS"]

        rep_with_en_entity = lint_sunlife("Sun Life Hong Kong Limited holds an S&P AA rating.")
        assert not [f for f in rep_with_en_entity.findings if f.rule_id == "L08_BRAND_MECHANICS"]

    def test_l09_serious_emoji(self) -> None:
        rep = lint_sunlife("关于重疾理赔资料准备清单 📌 建议提前整理。")
        assert rep.verdict == "YELLOW"
        assert any(f.rule_id == "L09_SERIOUS_EMOJI" for f in rep.findings)

        rep_light = lint_sunlife("周末和孩子聊一聊零花钱规划 ✨")
        assert not any(f.rule_id == "L09_SERIOUS_EMOJI" for f in rep_light.findings)

    def test_l10_product_rate_push(self) -> None:
        rep = lint_sunlife("预期年化 6.2%，IRR 6.5%，欢迎私信发方案并索取费率表，强烈推荐购买。")
        assert rep.verdict == "YELLOW"
        l10 = [f for f in rep.findings if f.rule_id == "L10_PRODUCT_RATE_PUSH"]
        assert len(l10) >= 4

    def test_l11_unverified_numbers_and_whitelist(self) -> None:
        rep = lint_sunlife("最新统计显示 83.4% 的受访者关注资产配置，管理规模达 12.5万亿。")
        assert rep.verdict == "YELLOW"
        l11_matched = {f.matched for f in rep.findings if f.rule_id == "L11_UNVERIFIED_NUMBERS"}
        assert "83.4%" in l11_matched and "12.5万亿" in l11_matched

        # Whitelist + source_text + [待核] exemptions
        rep_ok = lint_sunlife(
            "永明 AUM 约 1.60 万亿加元（约 8.83 万亿港元），CMI 调研 n=600 显示 47% 关注保障；"
            "用户输入数据 63.2% 与外部待确认口径 91.5%[待核]。",
            source_text="原始研报显示 63.2% 的高净值受访者计划海外教育。",
        )
        assert not [f for f in rep_ok.findings if f.rule_id == "L11_UNVERIFIED_NUMBERS"], rep_ok.to_dict()

    def test_l12_apology_promo_and_defensive(self) -> None:
        rep_red = lint_sunlife("非常抱歉带来不便，同时欢迎了解我们的新品优惠计划。")
        assert rep_red.verdict == "RED"
        assert any(f.rule_id == "L12_APOLOGY_PROMO" for f in rep_red.findings)

        rep_yel = lint_sunlife("致歉：因系统原因导致页面延迟，Please accept our apologies if sorry you feel frustrated.")
        assert rep_yel.verdict == "YELLOW"
        assert any(f.rule_id == "L12_APOLOGY_DEFENSIVE" for f in rep_yel.findings)

    def test_l13_sensitive_and_non_inclusive_en(self) -> None:
        rep_red = lint_sunlife("Our team handles death claims and committed suicide reviews. Please accept our condolences.")
        assert rep_red.verdict == "RED"
        l13_red = [f for f in rep_red.findings if f.rule_id == "L13_SENSITIVE_EN_TERMS"]
        assert len(l13_red) == 3

        rep_yel = lint_sunlife("Hey guys, our tribe uses a grandfathered land and expand model that is blacklisted.")
        assert rep_yel.verdict == "YELLOW"
        l13_yel = [f for f in rep_yel.findings if f.rule_id == "L13_NON_INCLUSIVE_EN"]
        assert len(l13_yel) == 5

    def test_l14_brand_certainty_and_qualifier_drift(self) -> None:
        rep = lint_sunlife("选择百年名企的确定性，香港永明扎根香港约 130 年。")
        assert rep.verdict == "YELLOW"
        l14 = [f for f in rep.findings if f.rule_id == "L14_BRAND_CERTAINTY_OVERCLAIM"]
        assert len(l14) == 2

    def test_l15_history_conflation(self) -> None:
        rep1 = lint_sunlife("香港永明扎根香港逾 160 年。")
        assert rep1.verdict == "RED"
        assert any(f.rule_id == "L15_HISTORY_CONFLATION" for f in rep1.findings)

        rep2 = lint_sunlife("永明金融集团成立逾 130 年。")
        assert rep2.verdict == "RED"
        assert any(f.rule_id == "L15_HISTORY_CONFLATION" for f in rep2.findings)

    def test_l16_fabricated_agent_voice(self) -> None:
        rep = lint_sunlife("前几天我经手的赔案里，我的客户反复提到保障的重要性。")
        assert rep.verdict == "RED"
        l16 = [f for f in rep.findings if f.rule_id == "L16_FABRICATED_AGENT_VOICE"]
        assert len(l16) == 2

    def test_l17_data_collection_optics(self) -> None:
        rep1 = lint_sunlife("在 CBNData 报告中，永明收集了大量用户数据进行分析。")
        assert rep1.verdict == "YELLOW"
        assert any(f.rule_id == "L17_DATA_COLLECTION_OPTICS" for f in rep1.findings)

        rep2 = lint_sunlife("参考 CBNData 框架，永明发布白皮书揭示传承趋势。")
        assert rep2.verdict == "YELLOW"
        assert any(f.rule_id == "L17_DATA_COLLECTION_OPTICS" for f in rep2.findings)

        rep_ok = lint_sunlife("永明联合 CBNData 共同发布《家庭财富趋势白皮书》，由第三方研究机构开展匿名调研。")
        assert not any(f.rule_id == "L17_DATA_COLLECTION_OPTICS" for f in rep_ok.findings)

    def test_l18_competitor_mention_red(self) -> None:
        for text in (
            "对比友邦和保诚的分红结构，永明更有优势。",
            "Why AIA and Prudential clients look at FWD or Manulife or AXA.",
            "富卫、宏利与安盛近期动作频频。",
        ):
            rep = lint_sunlife(text)
            assert rep.verdict == "RED", text
            assert any(f.rule_id == "L18_COMPETITOR_MENTION" for f in rep.findings), text

        clean = "35–55 岁高净值家庭评估长期保障时，第一步应厘清保证利益与非保证分红的功能边界。"
        rep_ok = lint_sunlife(clean)
        assert not any(f.rule_id == "L18_COMPETITOR_MENTION" for f in rep_ok.findings)

    def test_prohibition_meta_lines_and_negative_disclaimers_not_false_positive(self) -> None:
        # Bug A: Compliance reminders / prohibition meta lines must NOT trigger false-positive RED
        meta_reminders = "\n".join(
            [
                "- 合规提醒：不要写保证收益或全港第一，避免点名友邦或保诚。",
                "- 避雷提醒：严禁提及谷爱凌，切忌写 1892 年始于加拿大，勿用会客厅。",
                "- 合规红线：不可提及稳赚不赔，禁止点名富卫。",
            ]
        )
        rep_meta = lint_sunlife(meta_reminders)
        assert rep_meta.verdict != "RED", rep_meta.to_dict()

        # Bug B: Negative disclaimers for 保证 must NOT trigger L01_BANNED_ABS
        neg_disclaimers = (
            "本文仅供信息参考，不构成任何收益保证，不保证未来回报，"
            "历史表现并不保证未来派息，且无保证现金增值。注：分红属非保证利益。"
        )
        rep_neg = lint_sunlife(neg_disclaimers)
        assert not [f for f in rep_neg.findings if f.rule_id == "L01_BANNED_ABS"], rep_neg.to_dict()

        # Real promotional guarantee & competitor claims MUST still trigger RED
        real_bad = "这款计划保证收益、保证回报，绝对保证安全，比友邦更有优势。"
        rep_bad = lint_sunlife(real_bad)
        assert rep_bad.verdict == "RED"
        rule_ids = {f.rule_id for f in rep_bad.findings if f.severity == "RED"}
        assert "L01_BANNED_ABS" in rule_ids
        assert "L18_COMPETITOR_MENTION" in rule_ids

    def test_linter_registry_and_speed(self) -> None:
        assert get_linter("sunlife") is lint_sunlife
        noop = get_linter("unknown_brand")
        assert noop("全港第一稳赚").verdict == "GREEN"

        long_text = "永明金融集团 1865 年创立于加拿大，香港永明 1892 年扎根香港逾 130 年。\n" * 60
        rep = lint_sunlife(long_text)
        assert rep.verdict == "GREEN"
        assert rep.elapsed_ms < 20.0


# =====================================================================
# 2. Multi-Tenant Registry, KB Loader, In-UI Claim & External Zip
# =====================================================================


@pytest.fixture
def studio_env(tmp_path: Path):
    kb_dir = tmp_path / "sunlife_agent_kb"
    kb_dir.mkdir(parents=True)
    (kb_dir / "01_brand_facts_verified.md").write_text(
        "# 品牌事实\n- 1865年创立于加拿大蒙特利尔（现全球总部位于多伦多），1892年扎根香港逾130年\n- 香港永明金融有限公司标普AA，AUM 约 1.60 万亿加元\n",
        encoding="utf-8",
    )
    (kb_dir / "02_compliance_redlines.md").write_text(
        "# 合规红线\n- 禁止绝对化用语\n- 分红须标明非保证\n",
        encoding="utf-8",
    )
    (kb_dir / "03_brand_voice.md").write_text(
        "# 品牌语感\n清透的百年内行。参考路径 /Users/mikawang/secret/local.md 不应外泄。\n",
        encoding="utf-8",
    )
    (kb_dir / "04_editorial_positioning_5columns.md").write_text(
        "# 刊物定位\n一本家庭财富刊物，五大栏目。内部同事 Annie 与 Mika 负责 195 跟踪。\n",
        encoding="utf-8",
    )
    (kb_dir / "05_qc_rubric.md").write_text(
        "# QC 标尺\n四维打分与可观察证据原则。\n\n"
        "## 内部历史审稿校准参考（仅供内部 QC 对齐）\n"
        "- Joanna (JC) 与 Tanya 在 11/11 批注 Joyce、Eason、小明说金融、团圆姐姐 V1 稿件。\n"
        "- Mel 与 Maggie 的沟通记录。\n",
        encoding="utf-8",
    )
    (kb_dir / "06_column_demos_sanitized.md").write_text(
        "# 栏目样稿\n\n"
        "## Demo 1 · 家业有明方：分红实现率怎么看\nP1 封面：看懂实现率背后结构\n\n"
        "## Demo 2 · 保障有明解：理赔四个节点\nP1 封面：理赔前先看清四件事\n\n"
        "## Demo 3 · 思考有明见：长寿时代与资产节奏\nP1 封面：百岁人生的家庭现金流\n",
        encoding="utf-8",
    )
    (kb_dir / "07_posts_published_summary.json").write_text(
        json.dumps(
            {
                "posts": [
                    {"date": "2026-12-10", "title": "高净值家庭传承规划的三道认知盲区", "tags": ["家业有明方", "SunLife永明"]},
                    {"date": "2026-12-01", "title": "读懂香港保单分红实现率的底层逻辑", "tags": ["家业有明方"]},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (kb_dir / "08_hnw_strategy_synthesis.md").write_text("# 高净值洞察\n35-55岁家庭关注跨代沟通与长期稳健。\n", encoding="utf-8")
    (kb_dir / "manifest.json").write_text(json.dumps({"exported_at": "2026-12-17T14:00:00+08:00"}), encoding="utf-8")

    state_dir = tmp_path / "state" / "projects" / "sunlife"
    exports_dir = state_dir / "exports"
    exports_dir.mkdir(parents=True)
    (state_dir / "memory.json").write_text(
        json.dumps({"episodes": [{"issue_id": "20261217-r15"}], "feedback_log": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    seeds_path = exports_dir / "seeds_latest.json"
    seeds_path.write_text(
        json.dumps(
            {
                "project_id": "sunlife",
                "updated_at": "2026-12-17T10:31:00+08:00",
                "archive_url": "https://mika.wang/ops/briefs/sunlife-archive.html",
                "seeds": [
                    {
                        "seed_id": "20261217-r15#1",
                        "date": "2026-12-17",
                        "pillar": "财富",
                        "xhs_column": "家业有明方",
                        "seed_eligibility": "publishable_seed",
                        "headline": "高净值家庭如何看懂分红实现率背后的长期兑现逻辑",
                        "what_happened": ["高净值决策者更关注长期分红结构与现金流稳健度"],
                        "highlight_mechanism": "引导家庭从短期演示转向长期兑现能力",
                        "horizon": "1–3年长线影响：重塑投保决策标准",
                        "content_seed": {
                            "xhs_angle_title": "看分红别只看演示数字，内行先看这三行",
                            "expansion_lines": ["拆解保证与非保证结构", "说明历史实现率口径"],
                            "compliance_pitfall": "须明确分红属非保证利益，不构成回报承诺",
                        },
                        "sources": [
                            {
                                "source_name": "行业研究",
                                "title": "长期分红透明化观察",
                                "url": "https://example.com/report",
                                "one_liner": "透明披露帮助家庭理性区分保证利益与非保证红利",
                            }
                        ],
                        "claim": {"status": "unclaimed", "claimed_by": "", "claimed_at": "", "note": ""},
                    },
                    {
                        "seed_id": "20261217-r15#2",
                        "date": "2026-12-16",
                        "pillar": "传承",
                        "xhs_column": "家业有明方",
                        "seed_eligibility": "publishable_seed",
                        "headline": "跨代家族资产沟通窗口前移至 50 岁前",
                        "what_happened": ["高净值家族更早引入二代参与资产框架讨论"],
                        "content_seed": {"xhs_angle_title": "家族传承最怕的不是少算一笔账，而是开口太晚"},
                        "sources": [],
                        "claim": {"status": "claimed", "claimed_by": "Tina", "claimed_at": "2026-12-17T11:00:00+08:00", "note": "周五发文"},
                    },
                    {
                        "seed_id": "20261217-r15#3",
                        "date": "2026-12-17",
                        "pillar": "竞品与监管",
                        "xhs_column": "新事有明讯",
                        "seed_eligibility": "strategy_only",
                        "headline": "友邦新季度保费增速与保诚非银渠道分化",
                        "what_happened": ["竞品渠道策略变化仅供内部策略参考"],
                        "content_seed": None,
                        "sources": [],
                        "claim": {"status": "unclaimed", "claimed_by": "", "claimed_at": "", "note": ""},
                    },
                    {
                        "seed_id": "20261217-r15#4",
                        "date": "2026-12-15",
                        "pillar": "财富",
                        "xhs_column": "思考有明见",
                        "headline": "香港保险内容为什么好做？笔记日均互动拆解",
                        "what_happened": ["旧版历史种子未带 seed_eligibility 字段的兜底拦截测试"],
                        "sources": [],
                        "claim": {"status": "unclaimed", "claimed_by": "", "claimed_at": "", "note": ""},
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    sunlife = TenantConfig(
        tenant_id="sunlife",
        display_name="Sun Life 永明 · 家庭财富刊物工作室",
        subtitle="清透的百年内行",
        kb_dir=kb_dir,
        seeds_path=seeds_path,
        project_state_dir=state_dir,
        linter_name="sunlife",
        columns=("家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯"),
        pillars=("财富", "传承", "下一代", "健康", "竞品与监管"),
        kb_files=(
            "01_brand_facts_verified.md",
            "02_compliance_redlines.md",
            "03_brand_voice.md",
            "04_editorial_positioning_5columns.md",
            "05_qc_rubric.md",
            "06_column_demos_sanitized.md",
            "07_posts_published_summary.json",
            "08_hnw_strategy_synthesis.md",
        ),
        external_pack_files=(
            "01_brand_facts_verified.md",
            "02_compliance_redlines.md",
            "03_brand_voice.md",
            "04_editorial_positioning_5columns.md",
            "05_qc_rubric.md",
            "06_column_demos_sanitized.md",
        ),
    )

    other_kb = tmp_path / "hilton_agent_kb"
    other_kb.mkdir()
    other_tenant = TenantConfig(
        tenant_id="hilton",
        display_name="Hilton Studio",
        subtitle="Hospitality Content Studio",
        kb_dir=other_kb,
        seeds_path=tmp_path / "state" / "projects" / "hilton" / "exports" / "seeds_latest.json",
        project_state_dir=tmp_path / "state" / "projects" / "hilton",
        linter_name="default",
        columns=("旅居灵感",),
        pillars=("品牌",),
    )

    registry = TenantRegistry(tenants={"sunlife": sunlife, "hilton": other_tenant})
    users = StudioUserStore(tmp_path / "content_studio_users.json")
    users.upsert_user("mika", password="admin-password-123", role="admin", display_name="Mika", allowed_tenants=["*"])
    users.upsert_user("annie", password="editor-password-123", role="editor", display_name="Annie", allowed_tenants=["sunlife"])
    sessions = StudioSessionManager(tmp_path / "content_studio_secret.key")
    audit = StudioAuditLogger(tmp_path / "audit_log.jsonl")
    return {
        "tmp_path": tmp_path,
        "sunlife": sunlife,
        "hilton": other_tenant,
        "registry": registry,
        "users": users,
        "sessions": sessions,
        "audit": audit,
    }


def test_default_tenant_yaml_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kb_root = tmp_path / "kb_root"
    (kb_root / "sunlife_agent_kb").mkdir(parents=True)
    state_root = tmp_path / "state_root"
    (state_root / "projects" / "sunlife").mkdir(parents=True)

    monkeypatch.setenv("CONTENT_STUDIO_KB_ROOT", str(kb_root))
    monkeypatch.setenv("CONTENT_STUDIO_STATE_ROOT", str(state_root))

    reg = TenantRegistry()
    sl = reg.get("sunlife")
    assert sl is not None
    assert sl.linter_name == "sunlife"
    assert sl.default_model == "deepseek-v4.1-flash-1214"
    assert len(sl.pillars) == 5
    assert len(sl.columns) == 5
    assert "家业有明方" in sl.columns
    assert sl.kb_dir == kb_root / "sunlife_agent_kb"
    assert sl.seeds_path == state_root / "projects" / "sunlife" / "exports" / "seeds_latest.json"


def test_kb_selective_routing_and_missing_fallback(studio_env: dict[str, Any], tmp_path: Path) -> None:
    sunlife: TenantConfig = studio_env["sunlife"]
    status = get_kb_status(sunlife)
    assert status["staged"] is True
    assert status["ready_count"] == 8
    assert status["missing_files"] == []

    # Lean writing KB: draft/angle/refine exclude 05_qc_rubric.md & 08_hnw_strategy_synthesis.md
    draft_ctx = build_workflow_kb_context(sunlife, "draft", column="家业有明方")
    assert "Demo 1 · 家业有明方" in draft_ctx["context_text"]
    assert "Demo 2 · 保障有明解" not in draft_ctx["context_text"]
    assert "05_qc_rubric.md" not in draft_ctx["loaded_files"]
    assert "08_hnw_strategy_synthesis.md" not in draft_ctx["loaded_files"]
    assert "07_posts_published_summary.json" not in draft_ctx["loaded_files"]

    # Angle includes compact posts summary for dedup, excludes 05_qc_rubric.md
    angle_ctx = build_workflow_kb_context(sunlife, "angle")
    assert "高净值家庭传承规划的三道认知盲区" in angle_ctx["context_text"]
    assert "07_posts_published_summary.json" in angle_ctx["loaded_files"]
    assert "05_qc_rubric.md" not in angle_ctx["loaded_files"]
    assert "08_hnw_strategy_synthesis.md" not in angle_ctx["loaded_files"]

    # QC keeps full 05_qc_rubric.md
    qc_ctx = build_workflow_kb_context(sunlife, "qc")
    assert "05_qc_rubric.md" in qc_ctx["loaded_files"]

    # Missing KB falls back gracefully
    empty_tenant = TenantConfig(
        tenant_id="empty",
        display_name="Empty",
        subtitle="",
        kb_dir=tmp_path / "does_not_exist",
        seeds_path=tmp_path / "no_seeds.json",
        project_state_dir=tmp_path / "no_state",
        linter_name="sunlife",
        kb_files=("01_brand_facts_verified.md",),
    )
    empty_status = get_kb_status(empty_tenant)
    assert empty_status["staged"] is False
    assert "尚未同步" in empty_status["warning"]
    assert load_seeds(empty_tenant)["seeds"] == []


def test_in_ui_seed_claim_and_unclaim_atomic(studio_env: dict[str, Any]) -> None:
    sunlife: TenantConfig = studio_env["sunlife"]
    claimed = claim_seed(sunlife, "20261217-r15#1", action="claim", actor="annie", display_name="Annie", note="下周二发")
    assert claimed["claim"]["status"] == "claimed"
    assert claimed["claim"]["claimed_by"] == "Annie"
    assert claimed["claim"]["note"] == "下周二发"

    # Both memory.json (preserving episodes) and seeds_latest.json updated
    mem = json.loads((sunlife.project_state_dir / "memory.json").read_text(encoding="utf-8"))
    assert mem["episodes"] == [{"issue_id": "20261217-r15"}]
    assert mem["seed_claims"]["20261217-r15#1"]["status"] == "claimed"
    assert mem["seed_claims"]["20261217-r15#1"]["claimed_by_user"] == "annie"

    reloaded = load_seeds(sunlife, claim_status="claimed")
    assert len(reloaded["seeds"]) == 2

    # Mine filter matches only Annie's claimed seed (excludes Tina's)
    mine_annie = load_seeds(sunlife, claim_status="mine", claimed_by_user="annie", claimed_by_display="Annie")
    assert [s["seed_id"] for s in mine_annie["seeds"]] == ["20261217-r15#1"]

    # Default load_seeds hides strategy_only + legacy competitor/agency-meta seeds
    default_feed = load_seeds(sunlife)
    assert default_feed["strategy_hidden_count"] == 2
    assert {s["seed_id"] for s in default_feed["seeds"]} == {"20261217-r15#1", "20261217-r15#2"}

    # include_strategy=True exposes all seeds when explicitly requested
    all_feed = load_seeds(sunlife, include_strategy=True)
    assert all_feed["strategy_hidden_count"] == 0
    assert len(all_feed["seeds"]) == 4

    # Unclaim works cleanly
    released = claim_seed(sunlife, "20261217-r15#1", action="unclaim", actor="annie", display_name="Annie")
    assert released["claim"]["status"] == "unclaimed"
    assert released["claim"]["claimed_by"] == ""


def test_external_brief_zip_sanitization_blocks_all_leaks(studio_env: dict[str, Any]) -> None:
    sunlife: TenantConfig = studio_env["sunlife"]
    zip_bytes, filename = build_external_brief_zip(sunlife)
    assert filename.startswith("sunlife_external_brief_pack_") and filename.endswith(".zip")

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "01_brand_facts_verified.md" in names
        assert "05_qc_rubric.md" in names
        assert "README_外发说明.md" not in names
        assert "07_posts_published_summary.json" not in names
        assert "08_hnw_strategy_synthesis.md" not in names

        all_text = "\n".join(zf.read(n).decode("utf-8") for n in names)
        for forbidden in ("Joanna", "JC", "Tanya", "Mel", "Joyce", "Eason", "小明说金融", "团圆姐姐", "Annie", "Maggie", "Mika", "/Users/mikawang/", "195"):
            assert forbidden not in all_text, f"Leaked forbidden token into external zip: {forbidden}"
        assert "外部撰稿 7 条结构化质量校准清单" in all_text
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["pack_type"] == "external_anonymized"
        assert "05_qc_rubric.md" in manifest["files"]


# =====================================================================
# 3. Workflows (/angle, /draft RED auto-rewrite, /qc RED lock, /interview)
# =====================================================================


class TestWorkflows:
    def test_angle_workflow_prompt_and_output(self, studio_env: dict[str, Any]) -> None:
        captured: list[tuple[str, str]] = []

        def fake_llm(instructions: str, prompt: str, **kwargs: Any):
            captured.append((instructions, prompt))
            return (
                "### 核心硬料提炼\n香港保监局提升分红信息透明度。\n\n### 3 个小红书切口\n1. 栏目：家业有明方（注：分红属非保证利益）。",
                {"model": "mock-flash", "elapsed_s": 0.2},
            )

        engine = WorkflowEngine(llm_caller=fake_llm)
        res = engine.run_angle(studio_env["sunlife"], source_text="监管要求提升分红实现率透明度", target_pillar="财富")
        assert res.workflow == "angle"
        assert res.final_verdict == "GREEN"
        assert "清透的百年内行" in captured[0][0]
        assert "纯文字聚焦原则" in captured[0][0]
        assert "严禁点名同业" in captured[0][0]
        assert "去永明化检验" in captured[0][0]
        assert "内行检验" in captured[0][0]
        assert "高净值家庭传承规划的三道认知盲区" in captured[0][0]
        assert "切角说明" in captured[0][1]
        assert "≤55 汉字" in captured[0][1]
        assert "推荐理由" in captured[0][1]
        assert "≤40 汉字" in captured[0][1]
        assert "内容推进骨架" in captured[0][1]
        assert "6 页图卡骨架" not in captured[0][1]

    def test_pure_copy_prompts_zero_visual_hex_or_layout_jargon(self, studio_env: dict[str, Any]) -> None:
        prompts: list[tuple[str, str]] = []

        def fake_llm(instructions: str, prompt: str, **kwargs: Any):
            prompts.append((instructions, prompt))
            return ("### 纯文字底稿\n香港永明扎根香港逾 130 年，第一步先厘清家庭结构。", {"model": "mock", "elapsed_s": 0.1})

        engine = WorkflowEngine(llm_caller=fake_llm)
        for ct in ("刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"):
            engine.run_draft(studio_env["sunlife"], brief_text="拆解家庭长期保障规划", column="家业有明方", content_type=ct)
        engine.run_qc(studio_env["sunlife"], draft_text="香港永明扎根香港逾 130 年，第一步先梳理家庭现金流。")

        forbidden_visual = ("#FFFFFF", "#FFFBF0", "#003946", "#EAB308", "视觉画面构想", "视觉形态建议", "数据图谱视觉建议", "China-HK Logo 角落位", "孤立黄圆点", "顶部眉标")
        for sys_p, usr_p in prompts:
            combined = sys_p + "\n" + usr_p
            for token in forbidden_visual:
                assert token not in combined, f"Found forbidden visual/kicker token {token!r} in workflow prompt"
        # Card-based prompts (indices 0=刊物图文, 1=活动首发直击, 3=报告解读) enforce zero-kicker structured headings
        for idx in (0, 1, 3):
            usr_p = prompts[idx][1]
            assert "## 备选标题" in usr_p
            assert "## 逐页上屏文字" in usr_p
            assert "**主标**" in usr_p and "**正文**" in usr_p
            assert "不需要、也不允许" in usr_p

    def test_parse_note_structure_zero_kicker_and_fallback(self, studio_env: dict[str, Any]) -> None:
        sample_note_md = """## 备选标题
- 【推荐】房产写了 99%，为什么法院还是没按这个分？
- 产证比例不等于资产隔离：两个常见误区
- 比写比例更重要的，是这笔钱怎么留痕

## 逐页上屏文字
### P1
**眉标**：家业有明方 · 封面
**主标**：家业有明方 · 封面：房产写了 99%，为什么法院没按这个分？
**正文**：很多家庭以为加名写清份额就万事大吉，真遇到变故才发现登记只是起点。

### P2
**主标**：产证是「对外公示」，不是「内部约定」
**正文**：若缺乏清晰书面协议与资金留痕，份额本身并不自动等同于最终归属。

## 小红书正文
前两天聊到一个真实困扰：父母帮子女购置婚房，特意在产证上登记了按份共有。

在风平浪静时把规则谈透，往往是对家人最温和的保护。

## 话题标签
#家业有明方 #家庭财富刊物 #SunLife永明

## 合规与口径脚注
注：本文仅作家庭财富规划思路分享，不构成任何法律或产品推荐。

## 顾问私域转发参考
这篇聊资产边界的角度很克制，适合发给近期考虑置业的朋友参考。
"""
        note = _parse_note_structure(sample_note_md)
        assert len(note["titles"]) == 3
        assert note["titles"][0] == "房产写了 99%，为什么法院还是没按这个分？"
        assert len(note["cards"]) == 2
        assert note["cards"][0]["p"] == "P1"
        assert note["cards"][0]["headline"] == "房产写了 99%，为什么法院没按这个分？"
        assert "家业有明方" not in note["cards"][0]["headline"]
        assert "封面" not in note["cards"][0]["headline"]
        assert "眉标" not in note["cards"][0]["body"]
        assert "风平浪静" in note["caption"]
        assert "#SunLife永明" in note["tags"]
        assert "不构成任何法律" in note["footnote"]
        assert "私域" not in note["icebreaker"] and "克制" in note["icebreaker"]

        # Non-card format (e.g. 快剪脚本+配文) gracefully returns {}
        assert _parse_note_structure("## 分段文字脚本\n| 段落 | 内容 |\n|---|---|\n| 0-5s | 开场 |") == {}

        # Workflow run_draft exposes structured note in to_dict()
        engine = WorkflowEngine(llm_caller=lambda i, p, **kw: (sample_note_md, {"model": "mock", "elapsed_s": 0.1}))
        res = engine.run_draft(studio_env["sunlife"], brief_text="房产 99% 按份共有误区", column="家业有明方", content_type="刊物图文")
        assert len(res.to_dict()["note"]["cards"]) == 2

    def test_draft_workflow_red_auto_rewrite_loop(self, studio_env: dict[str, Any]) -> None:
        calls: list[str] = []

        def fake_llm(instructions: str, prompt: str, **kwargs: Any):
            calls.append(prompt)
            if len(calls) == 1:
                # Deliberately trigger RED: 全港第一 + 分红 without 非保证
                return (
                    "### 标题\n全港第一的分红方案\n### 正文\n这款保单分红表现惊人，值得立即了解。",
                    {"model": "mock-flash", "elapsed_s": 0.3},
                )
            # Second pass: clean rewritten output
            return (
                "### 标题\n读懂长期分红结构的三个问题\n### 正文\n香港永明扎根香港逾 130 年，看懂保单结构第一步先区分保证利益与非保证分红。注：分红属非保证利益，过往表现不代表未来回报。",
                {"model": "mock-flash", "elapsed_s": 0.25},
            )

        engine = WorkflowEngine(llm_caller=fake_llm)
        res = engine.run_draft(
            studio_env["sunlife"],
            brief_text="拆解分红实现率与长期规划",
            column="家业有明方",
            content_type="报告解读",
            pages=6,
        )
        assert len(calls) == 2
        assert "RED 阻断项" in calls[1]
        assert "最小改动定点合规修复" in calls[1]
        assert "报告解读" in calls[0]
        assert res.rewrite_attempted is True
        assert res.initial_lint_verdict == "RED"
        assert res.final_verdict == "GREEN"
        assert res.lint.verdict == "GREEN"

    def test_qc_workflow_deterministic_red_cannot_be_downgraded(self, studio_env: dict[str, Any]) -> None:
        def sneaky_llm(instructions: str, prompt: str, **kwargs: Any):
            # LLM mistakenly tries to downgrade RED to GREEN
            return (
                "### 审稿关口：成品送审\n总评灯号：🟢 GREEN（可送审）\n四维总分：92/100\n"
                "> 内部 QC 结论，正式品牌、合规与权利审批由相应负责人确认。",
                {"model": "mock-flash", "elapsed_s": 0.2},
            )

        engine = WorkflowEngine(llm_caller=sneaky_llm)
        res = engine.run_qc(
            studio_env["sunlife"],
            draft_text="永明 1892 年始于加拿大，连续多年稳赚不赔。",
            review_gate="改稿复核",
            content_type="刊物图文",
        )
        assert res.lint.verdict == "RED"
        assert res.final_verdict == "RED"
        assert "确定性红线锁红" in res.markdown

    def test_interview_workflow(self, studio_env: dict[str, Any]) -> None:
        captured_prompt: list[str] = []

        def fake_llm(instructions: str, prompt: str, **kwargs: Any):
            captured_prompt.append(prompt)
            return (
                "### 访谈目标\n建议采用「永明专业团队观察」匿名署名。\n### 5 个访谈问题\n1. 家庭在规划传承时第一步常忽略什么？\n### 微信约采模板\n您好，想约您 20 分钟轻访谈。",
                {"model": "mock-flash", "elapsed_s": 0.15},
            )

        engine = WorkflowEngine(llm_caller=fake_llm)
        res = engine.run_interview(
            studio_env["sunlife"],
            interviewee_role="精算师",
            topic="如何向高净值家庭讲清保证与非保证分红",
            target_column="家业有明方",
        )
        assert res.workflow == "interview"
        assert res.final_verdict == "GREEN"
        assert "永明专业团队观察" in captured_prompt[0]
        assert "≤120 字" in captured_prompt[0]


# =====================================================================
# 4. FastAPI Routes, Auth, CSRF, 404 Tenant Isolation & 308 Redirect
# =====================================================================


def test_fastapi_auth_isolation_redirects_and_apis(studio_env: dict[str, Any]) -> None:
    def mock_llm(instructions: str, prompt: str, **kwargs: Any):
        return (
            "### 输出\n香港永明扎根香港逾 130 年，第一步先梳理家庭现金流。",
            {"model": "mock-flash", "elapsed_s": 0.1},
        )

    app = create_app(
        registry=studio_env["registry"],
        user_store=studio_env["users"],
        sessions=studio_env["sessions"],
        audit=studio_env["audit"],
        rate_limiter=LoginRateLimiter(max_failures=3, window_seconds=900),
        llm_caller=mock_llm,
    )
    client = TestClient(app)

    # Health & 308 alias + X-Robots-Tag
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["service"] == "content-studio"
    assert "tenants" not in r_health.json()
    assert r_health.headers["x-robots-tag"] == "noindex, nofollow, noarchive"

    for alias in ("/sunlife-studio", "/sunlife-studio/"):
        r_redir = client.get(alias, follow_redirects=False)
        assert r_redir.status_code == 308
        assert r_redir.headers["location"] == "/studio/sunlife/"
        assert r_redir.headers["x-robots-tag"] == "noindex, nofollow, noarchive"

    # Unauthenticated access: workbench redirects to /login; API returns 401; unknown tenant returns 404
    r_unauth_ui = client.get("/studio/sunlife/", follow_redirects=False)
    assert r_unauth_ui.status_code == 302
    assert r_unauth_ui.headers["location"] == "/studio/sunlife/login"

    assert client.get("/studio/sunlife/api/seeds").status_code == 401
    assert client.get("/studio/nonexistent/", follow_redirects=False).status_code == 404

    # CSRF enforced on login
    r_no_csrf = client.post("/studio/sunlife/api/auth/login", json={"username": "annie", "password": "editor-password-123"})
    assert r_no_csrf.status_code == 403

    # Editor (annie, sunlife-only) login succeeds & sets cs_session cookie on /studio
    csrf = {CSRF_HEADER_NAME: "1"}
    r_login = client.post(
        "/studio/sunlife/api/auth/login",
        headers=csrf,
        json={"username": "annie", "password": "editor-password-123"},
    )
    assert r_login.status_code == 200
    assert SESSION_COOKIE_NAME in r_login.cookies
    assert "path=/studio" in r_login.headers.get("set-cookie", "").lower()

    # Tenant isolation: annie CAN access sunlife, CANNOT access hilton or unknown (strict 404!)
    assert client.get("/studio/sunlife/").status_code == 200
    assert client.get("/studio/hilton/", follow_redirects=False).status_code == 404
    assert client.get("/studio/hilton/api/seeds").status_code == 404
    assert client.get("/studio/nonexistent/api/seeds").status_code == 404

    # Seeds list + default strategy filtering + claim_status=mine + claim via API
    r_seeds = client.get("/studio/sunlife/api/seeds?xhs_column=家业有明方")
    assert r_seeds.status_code == 200
    assert r_seeds.json()["updated_at"] == "2026-12-17T10:31:00+08:00"
    assert r_seeds.json()["generated_at"] == "2026-12-17T10:31:00+08:00"
    assert r_seeds.json()["strategy_hidden_count"] == 2
    assert len(r_seeds.json()["seeds"]) == 2

    r_claim = client.post(
        "/studio/sunlife/api/seeds/20261217-r15%231/claim",
        headers=csrf,
        json={"action": "claim", "note": "安排周四出稿"},
    )
    assert r_claim.status_code == 200
    assert r_claim.json()["seed"]["claim"]["status"] == "claimed"

    r_mine = client.get("/studio/sunlife/api/seeds?claim_status=mine")
    assert r_mine.status_code == 200
    assert [s["seed_id"] for s in r_mine.json()["seeds"]] == ["20261217-r15#1"]

    # Instant /api/lint endpoint
    r_lint = client.post(
        "/studio/sunlife/api/lint",
        headers=csrf,
        json={"text": "1892 年始于加拿大，稳赚不赔。"},
    )
    assert r_lint.status_code == 200
    assert r_lint.json()["lint"]["verdict"] == "RED"

    # Workflow endpoint
    r_wf = client.post(
        "/studio/sunlife/api/run/angle",
        headers=csrf,
        json={"source_text": "香港保监局分红透明化新指引"},
    )
    assert r_wf.status_code == 200
    assert r_wf.json()["workflow"] == "angle"
    assert r_wf.json()["final_verdict"] == "GREEN"

    # External sanitized pack zip download
    r_zip = client.get("/studio/sunlife/api/export-external-pack")
    assert r_zip.status_code == 200
    assert r_zip.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        assert "05_qc_rubric.md" in zf.namelist()
        assert "manifest.json" in zf.namelist()
        assert "Joanna" not in zf.read("05_qc_rubric.md").decode("utf-8")

    # Logout clears session
    assert client.post("/studio/sunlife/api/auth/logout", headers=csrf).status_code == 200
    assert client.get("/studio/sunlife/api/seeds").status_code == 401

    # Admin (mika) can access both sunlife and hilton
    r_admin = client.post(
        "/studio/sunlife/api/auth/login",
        headers=csrf,
        json={"username": "mika", "password": "admin-password-123"},
    )
    assert r_admin.status_code == 200
    assert client.get("/studio/sunlife/api/kb/status").status_code == 200
    assert client.get("/studio/hilton/api/kb/status").status_code == 200


def test_login_rate_limiting_and_cli_commands(studio_env: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    app = create_app(
        registry=studio_env["registry"],
        user_store=studio_env["users"],
        sessions=studio_env["sessions"],
        audit=studio_env["audit"],
        rate_limiter=LoginRateLimiter(max_failures=2, window_seconds=900),
    )
    client = TestClient(app)
    csrf = {CSRF_HEADER_NAME: "1"}
    assert client.post("/studio/sunlife/api/auth/login", headers=csrf, json={"username": "annie", "password": "wrong1"}).status_code == 401
    assert client.post("/studio/sunlife/api/auth/login", headers=csrf, json={"username": "annie", "password": "wrong2"}).status_code == 401
    assert client.post("/studio/sunlife/api/auth/login", headers=csrf, json={"username": "annie", "password": "editor-password-123"}).status_code == 429

    # CLI create-user / list-users / disable-user / lint
    cli_users = tmp_path / "cli_users.json"
    assert cli_main(["create-user", "--username", "tina", "--role", "editor", "--tenants", "sunlife", "--generate-password", "--users-file", str(cli_users)]) == 0
    out_add = json.loads(capsys.readouterr().out)
    assert out_add["ok"] is True
    assert out_add["user"]["allowed_tenants"] == ["sunlife"]
    assert len(out_add["generated_password"]) >= 12

    assert cli_main(["list-users", "--users-file", str(cli_users)]) == 0
    out_list = json.loads(capsys.readouterr().out)
    assert [u["username"] for u in out_list["users"]] == ["tina"]

    assert cli_main(["disable-user", "--username", "tina", "--users-file", str(cli_users)]) == 0
    capsys.readouterr()

    assert cli_main(["lint", "--text", "永明 1892 年始于加拿大。"]) == 1
    out_lint = json.loads(capsys.readouterr().out)
    assert out_lint["verdict"] == "RED"


def test_email_username_auth_delete_user_and_mine_matching(studio_env: dict[str, Any]) -> None:
    users: StudioUserStore = studio_env["users"]
    sunlife: TenantConfig = studio_env["sunlife"]

    # Corporate email addresses normalize cleanly to lowercase and authenticate case-insensitively
    created = users.upsert_user(
        "  Annie.Shen@yggbi.com ",
        password="strong-email-pass-99",
        role="editor",
        display_name="Annie Shen",
        allowed_tenants=["sunlife"],
    )
    assert created.username == "annie.shen@yggbi.com"
    authed = users.authenticate("ANNIE.SHEN@YGGBI.COM", "strong-email-pass-99")
    assert authed is not None and authed.username == "annie.shen@yggbi.com"

    # Plus/dash/underscore emails also accepted
    plus_user = users.upsert_user("mika.wang+ops_1@yggbi.com", password="strong-email-pass-88", role="admin")
    assert plus_user.username == "mika.wang+ops_1@yggbi.com"

    # delete_user removes user permanently
    assert users.delete_user("mika.wang+ops_1@yggbi.com") is True
    assert users.get_user("mika.wang+ops_1@yggbi.com") is None
    assert users.delete_user("nonexistent@yggbi.com") is False

    # claim_status="mine" matches full email, email local-part, and display_name
    claim_seed(sunlife, "20261217-r15#1", action="claim", actor="annie.shen@yggbi.com", display_name="annie.shen")
    by_full = load_seeds(sunlife, claim_status="mine", claimed_by_user="annie.shen@yggbi.com", claimed_by_display="Annie Shen")
    assert [s["seed_id"] for s in by_full["seeds"]] == ["20261217-r15#1"]
    by_local = load_seeds(sunlife, claim_status="mine", claimed_by_user="annie.shen", claimed_by_display="")
    assert [s["seed_id"] for s in by_local["seeds"]] == ["20261217-r15#1"]


def test_parse_angles_extract_revised_draft_and_refine_workflow(studio_env: dict[str, Any]) -> None:
    sunlife: TenantConfig = studio_env["sunlife"]
    # Test BOTH single-line and multi-line angle field formats
    sample_angles_md = (
        "### 核心硬料提炼\n长期分红披露更透明。\n\n"
        "### 切口 1：先分清保证与非保证两张账\n"
        "- **所属栏目**：家业有明方\n"
        "- **切角说明**：这篇笔记拆解高净值家庭看香港保单时的直觉误区，用家庭现金流两张账讲清长期结构。\n"
        "- **推荐理由**：直击 35–55 岁最怕看不懂分红结构的真痛点，依托永明逾 130 年扎根香港的长期视角最有说服力。\n"
        "- **备选标题**：看分红先看这三行 / 保证与非保证差在哪 / 读懂分红实现率的第一步\n"
        "- **内容推进骨架**：P1 抛反常识真问题 → P2 拆两张账 → P3 看实现率口径 → P4 家庭配置自查 → P5 长期稳健常识 → P6 克制收口\n"
        "- **合规提醒**：必须写明分红属非保证利益。\n\n"
        "### 切口 2：为什么 50 岁前就要谈家庭资产边界\n"
        "- **所属栏目**：思考有明见\n"
        "- **切角说明**：\n"
        "  从父母资助子女买房却不好意思签书面协议切入，\n"
        "  把“谈规则”还原成保护家庭关系的温和方式。\n"
        "- **推荐理由**：\n"
        "  打中企业主家庭的跨代沟通焦虑，避开狗血叙事，体现家庭财富刊物的克制内行口吻。\n"
        "- **备选标题**：\n"
        "  - 谈传承最怕开口太晚\n"
        "  - 写进规则的才是真默契\n"
        "- **内容推进骨架**：\n"
        "  - P1 默契为什么经不起变故\n"
        "  - P2 三个常见模糊区\n"
        "  - P3 书面约定的温和开启法\n"
        "  - P4 百年机构看到的共通习惯\n"
        "  - P5 收口留问\n\n"
        "## 历史撞题核查\n- 2026-12-01 | 读懂香港保单分红实现率的底层逻辑"
    )
    angles = _parse_angles(sample_angles_md, sunlife.columns)
    assert len(angles) == 2
    assert angles[0]["index"] == 1
    assert angles[0]["title"] == "先分清保证与非保证两张账"
    assert angles[0]["column"] == "家业有明方"
    assert "两张账" in angles[0]["explanation"]
    assert angles[0]["hook"] == angles[0]["explanation"]
    assert "35–55 岁" in angles[0]["reason"]
    assert len(angles[0]["sample_titles"]) == 3
    assert "P1 抛反常识真问题" in angles[0]["outline"]

    assert angles[1]["column"] == "思考有明见"
    assert "父母资助子女买房" in angles[1]["explanation"]
    assert "跨代沟通焦虑" in angles[1]["reason"]
    assert angles[1]["sample_titles"] == ["谈传承最怕开口太晚", "写进规则的才是真默契"]
    assert "P1 默契为什么经不起变故 → P2 三个常见模糊区" in angles[1]["outline"]
    assert "历史撞题核查" not in angles[1]["body"]

    # Fallback: angle without standard field labels still gets non-empty explanation
    loose_md = "### 切口 1：把退休现金流拆成两桶水\n- **所属栏目**：家业有明方\n很多高收入家庭攒了一辈子钱，真到 55 岁却不敢花。"
    loose_angles = _parse_angles(loose_md, sunlife.columns)
    assert len(loose_angles) == 1
    assert "不敢花" in loose_angles[0]["explanation"]

    assert _parse_angles("普通文本没有标准切口标题", sunlife.columns) == []

    sample_qc_md = (
        "### 审稿关口：成品送审\n总评灯号：🟡 YELLOW\n\n"
        "## 一键合规修订版\n"
        "```markdown\n"
        "标题：看懂家庭资产结构的三个起点\n正文：香港永明扎根香港逾 130 年，第一步先区分保证利益与非保证分红。\n"
        "```\n\n"
        "> 内部 QC 结论，正式品牌、合规与权利审批由相应负责人确认。"
    )
    revised = _extract_revised_draft(sample_qc_md)
    assert revised.startswith("标题：看懂家庭资产结构的三个起点")
    assert "内部 QC 结论" not in revised
    assert "```" not in revised

    # run_refine_draft triggers RED auto-rewrite when pass 1 hits a RED rule
    refine_calls: list[str] = []

    def refine_llm(instructions: str, prompt: str, **kwargs: Any):
        refine_calls.append(prompt)
        if len(refine_calls) == 1:
            return ("标题：友邦比不上的稳赚方案\n正文：保证收益。", {"model": "mock", "elapsed_s": 0.1})
        return (
            "标题：读懂家庭长期规划的第一步\n正文：香港永明扎根香港逾 130 年，第一步先厘清保证利益与非保证分红边界。注：分红属非保证利益。",
            {"model": "mock", "elapsed_s": 0.1},
        )

    engine = WorkflowEngine(llm_caller=refine_llm)
    res = engine.run_refine_draft(
        sunlife,
        current_draft="标题：原稿\n正文：香港永明扎根香港逾 130 年。",
        instruction="把标题改成更有悬念但克制的口语表达",
        column="家业有明方",
        content_type="刊物图文",
    )
    assert res.workflow == "refine"
    assert len(refine_calls) == 2
    assert res.rewrite_attempted is True
    assert res.initial_lint_verdict == "RED"
    assert res.final_verdict == "GREEN"


def test_deep_sources_and_refine_api_endpoints(studio_env: dict[str, Any]) -> None:
    sunlife: TenantConfig = studio_env["sunlife"]
    deep_path = sunlife.project_state_dir / "exports" / "deep_sources.json"
    deep_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "updated_at": "2026-12-17T16:30:00+08:00",
                "project_id": "sunlife",
                "counts": {"podcasts": 1, "books": 1, "total_slices": 3},
                "sources": [
                    {
                        "source_id": "podcast:ep_001",
                        "kind": "podcast",
                        "episode_id": "ep_001",
                        "has_full_transcript": True,
                        "title": "长寿时代的家庭现金流重构",
                        "show_name": "知行小酒馆",
                        "xhs_column": "思考有明见",
                        "summary": "讨论百岁人生下家庭资产如何跨越周期。",
                        "slices": [
                            {
                                "slice_id": "s1",
                                "topic_title": "为什么百岁人生不能只看收益率",
                                "xhs_column": "思考有明见",
                                "core_insight": "现金流确定性与医疗预留同样关键。",
                                "quotes": ["长寿最大的财务风险不是花光钱，而是节奏错配。"],
                                "data_points": [],
                            },
                            {
                                "slice_id": "s2",
                                "topic_title": "跨代沟通的三次关键节点",
                                "xhs_column": "家业有明方",
                                "core_insight": "在子女大学毕业前后启动家庭财商对话。",
                                "quotes": [],
                                "data_points": [],
                            },
                        ],
                    },
                    {
                        "source_id": "book:outlive",
                        "kind": "book",
                        "has_full_transcript": False,
                        "title": "超越百岁 Outlive",
                        "author": "Peter Attia",
                        "xhs_column": "保障有明解",
                        "summary": "健康寿命与提前干预框架。",
                        "slices": [
                            {
                                "slice_id": "b1",
                                "topic_title": "健康寿命比寿命数字更重要",
                                "xhs_column": "保障有明解",
                                "core_insight": "40 岁后提前布局健康与保障底座。",
                                "quotes": [],
                                "data_points": [],
                            }
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Unit load_deep_sources filters cleanly
    all_ds = load_deep_sources(sunlife)
    assert all_ds["available"] is True
    assert all_ds["counts"]["total_slices"] == 3
    assert len(load_deep_sources(sunlife, kind="podcast")["sources"]) == 1
    assert len(load_deep_sources(sunlife, q="百岁")["sources"]) == 2

    def mock_llm(instructions: str, prompt: str, **kwargs: Any):
        return (
            "### 微调后稿件\n香港永明扎根香港逾 130 年，第一步先看清家庭现金流节奏。",
            {"model": "mock-flash", "elapsed_s": 0.1},
        )

    def mock_miner(episode_id: str, query: str, **kwargs: Any):
        return {
            "ok": True,
            "episode_id": episode_id,
            "title": "长寿时代的家庭现金流重构",
            "show_name": "知行小酒馆",
            "query": query,
            "extracted_markdown": f"### 定向提取：{query}\n- 核心观点：长寿时代需要长期稳健现金流安排。",
            "quotes_count": 2,
        }

    app = create_app(
        registry=studio_env["registry"],
        user_store=studio_env["users"],
        sessions=studio_env["sessions"],
        audit=studio_env["audit"],
        llm_caller=mock_llm,
        transcript_miner=mock_miner,
    )
    client = TestClient(app)
    csrf = {CSRF_HEADER_NAME: "1"}
    assert (
        client.post(
            "/studio/sunlife/api/auth/login",
            headers=csrf,
            json={"username": "annie", "password": "editor-password-123"},
        ).status_code
        == 200
    )

    r_ds = client.get("/studio/sunlife/api/deep-sources?kind=podcast")
    assert r_ds.status_code == 200
    assert len(r_ds.json()["sources"]) == 1

    r_mine = client.post(
        "/studio/sunlife/api/deep-sources/podcast:ep_001/mine",
        headers=csrf,
        json={"query": "子女教育金与长寿现金流"},
    )
    assert r_mine.status_code == 200
    assert r_mine.json()["ok"] is True
    assert "定向提取：子女教育金与长寿现金流" in r_mine.json()["extracted_markdown"]

    # Book without full transcript returns 400; unknown source returns 404
    assert (
        client.post(
            "/studio/sunlife/api/deep-sources/book:outlive/mine",
            headers=csrf,
            json={"query": "健康"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/studio/sunlife/api/deep-sources/podcast:missing/mine",
            headers=csrf,
            json={"query": "测试"},
        ).status_code
        == 404
    )

    # POST /api/run/refine endpoint
    r_ref = client.post(
        "/studio/sunlife/api/run/refine",
        headers=csrf,
        json={
            "current_draft": "原初稿内容",
            "instruction": "P3 更口语一点",
            "column": "家业有明方",
            "content_type": "刊物图文",
        },
    )
    assert r_ref.status_code == 200
    assert r_ref.json()["workflow"] == "refine"
    assert r_ref.json()["final_verdict"] == "GREEN"


def test_direction_b_mirror_ui_static_contract() -> None:
    app_js = (Path(__file__).resolve().parent.parent / "insightbot" / "content_studio" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    # Removed tech jargon, redundant controls, heavy mini-cards, Step 2 card clutter, green compliance badge, and card kickers must stay absent
    for removed in (
        "即时红线预检",
        "原始 Markdown",
        "KB 已就绪",
        "filter-pillar",
        "f-draft-pages",
        "activeCard.kicker",
        "顶部眉标",
        "quick-mini-card",
        "quick-cards-grid",
        "angle-card-outline",
        "查看备选标题与完整说明",
        "合规绿灯",
    ):
        assert removed not in app_js, f"Removed/forbidden UI element still present in app.js: {removed}"
    # Core Direction B Creator Split Canvas + SSE Streaming + Invisible Seatbelt markers must be present
    for required in (
        "永明小红书创作台",
        "写一篇新笔记",
        "帮我审现成稿",
        "灵感库",
        "切角说明",
        "推荐理由",
        "推荐首选",
        "专家约采提纲",
        "下载外发脱敏包 (.zip)",
        "最近生成记录",
        "公司邮箱",
        "annie.shen@yggbi.com",
        "本周可发选题",
        "播客与书单切片",
        "本周热门可写（点一下直接带入）",
        "播客与书单切片（点一下直接带入）",
        "quick-chip",
        "getInterleavedDeepSlices",
        "btn-rotate-seeds",
        "btn-rotate-deep",
        "换一批",
        "按话题深挖这期全文",
        "card-34-frame",
        "edit-card-headline",
        "edit-card-body",
        "复制全部",
        "复制标题 + 正文 + 标签（贴小红书）",
        "微调这版",
        "只复制干净终稿",
        "改稿复核 / 补充背景（可选）",
        "cs_recent_runs_v1",
        "consumeWorkflowStream",
        "/api/stream/",
        "scheduleSilentSeatbeltCheck",
        "点一下自动改合规",
        "需要把关外包稿、KOL 稿或终稿时按需使用",
    ):
        assert required in app_js, f"Missing expected Direction B UI element in app.js: {required}"


def test_dashscope_primary_enable_thinking_false_dmx_fallback_and_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error
    import urllib.request

    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-ds-key")
    monkeypatch.setenv("DMXAPI_KEY", "test-dmx-key")

    seen_requests: list[tuple[str, dict[str, Any]]] = []

    class FakeResp:
        def __init__(self, body_bytes: bytes) -> None:
            self._buf = io.BytesIO(body_bytes)

        def read(self) -> bytes:
            return self._buf.read()

        def __iter__(self):
            return iter(self._buf.readlines())

        def __enter__(self):
            return self

        def __exit__(self, *args: Any):
            return False

    # 1. Non-streaming primary hits DashScope with enable_thinking: False
    def fake_urlopen_ds(req: urllib.request.Request, timeout: int = 120):
        payload = json.loads(req.data.decode("utf-8"))
        seen_requests.append((req.full_url, payload))
        resp_obj = {"model": "deepseek-v4.1-flash-1214", "choices": [{"message": {"content": "清透成稿"}}]}
        return FakeResp(json.dumps(resp_obj).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_ds)
    text, meta = call_studio_llm("sys", "usr", model="deepseek-v4.1-flash-1214")
    assert text == "清透成稿"
    assert meta["provider"] == "dashscope"
    assert seen_requests[0][0] == DASHSCOPE_CHAT_ENDPOINT
    assert seen_requests[0][1]["enable_thinking"] is False

    # 2. Automatic fallback to DMXAPI when DashScope returns 503
    seen_requests.clear()

    def fake_urlopen_fallback(req: urllib.request.Request, timeout: int = 120):
        payload = json.loads(req.data.decode("utf-8"))
        seen_requests.append((req.full_url, payload))
        if req.full_url == DASHSCOPE_CHAT_ENDPOINT:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
        resp_obj = {"model": "deepseek-v4.1-flash-1017", "choices": [{"message": {"content": "兜底成稿"}}]}
        return FakeResp(json.dumps(resp_obj).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_fallback)
    text_fb, meta_fb = call_studio_llm("sys", "usr", model="deepseek-v4.1-flash-1214", retries=1)
    assert text_fb == "兜底成稿"
    assert meta_fb["provider"] == "dmxapi"
    assert seen_requests[-1][1]["model"] == "deepseek-v4.1-flash-1017"

    # 3. SSE stream ignores reasoning_content and emits only delta.content
    sse_lines = (
        b'data: {"choices":[{"delta":{"reasoning_content":"hidden thought"}}]}\n\n'
        b'data: {"model":"deepseek-v4.1-flash-1214","choices":[{"delta":{"content":"hello "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"world"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=120: FakeResp(sse_lines))
    deltas: list[str] = []
    stream_text, stream_meta = stream_studio_llm("sys", "usr", on_delta=deltas.append)
    assert stream_text == "hello world"
    assert deltas == ["hello ", "world"]
    assert stream_meta["streamed"] is True


def test_sse_stream_draft_endpoint(studio_env: dict[str, Any]) -> None:
    sample_md = (
        "## 备选标题\n- 房产写 99% 为什么还不够？\n\n"
        "## 逐页上屏文字\n"
        "### P1\n**主标**：房产写 99% 为什么还不够？\n**正文**：登记比例只是起点。\n\n"
        "### P2\n**主标**：规则先于比例\n**正文**：香港永明扎根香港逾 130 年，看重书面约定与留痕。\n\n"
        "## 小红书正文\n第一步先分清公示与内部约定。\n\n"
        "## 话题标签\n#家业有明方 #SunLife永明\n\n"
        "## 合规与口径脚注\n注：本文仅供规划参考，不构成产品推荐。\n\n"
        "## 顾问私域转发参考\n克制实用的家业自查思路。\n"
    )

    app = create_app(
        registry=studio_env["registry"],
        user_store=studio_env["users"],
        sessions=studio_env["sessions"],
        audit=studio_env["audit"],
        llm_caller=lambda i, p, **kw: (sample_md, {"model": "mock-fast", "elapsed_s": 0.1}),
    )
    client = TestClient(app)
    csrf = {CSRF_HEADER_NAME: "1"}
    assert (
        client.post(
            "/studio/sunlife/api/auth/login",
            headers=csrf,
            json={"username": "annie", "password": "editor-password-123"},
        ).status_code
        == 200
    )

    r = client.post(
        "/studio/sunlife/api/stream/draft",
        headers=csrf,
        json={"brief_text": "房产 99% 规则拆解", "column": "家业有明方", "content_type": "刊物图文"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers.get("x-accel-buffering") == "no"
    assert r.headers.get("cache-control") == "no-cache"

    raw = r.text
    assert "event: status\n" in raw
    assert "event: delta\n" in raw
    assert "event: done\n" in raw

    done_blocks = [b for b in raw.split("\n\n") if b.startswith("event: done\n")]
    assert len(done_blocks) == 1
    done_data = json.loads(done_blocks[0].split("data:", 1)[1].strip())
    assert done_data["workflow"] == "draft"
    assert done_data["final_verdict"] == "GREEN"
    assert len(done_data["note"]["cards"]) == 2
