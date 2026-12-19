"""Unit tests for scripts/export_sunlife_kb.py (Phase 2A KB Export Pipeline)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "export_sunlife_kb.py"
SPEC = importlib.util.spec_from_file_location("export_sunlife_kb", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
import sys

sys.modules["export_sunlife_kb"] = mod
SPEC.loader.exec_module(mod)


def _create_synthetic_source_tree(root: Path, *, include_skills: bool = True) -> Path:
    """Create a complete synthetic read-only Sun Life asset tree under `root`."""
    # 1. sheet_品牌事实库.json (mirrors all 11 records + corrupted WeCom option strings)
    facts_path = root / mod.REL_BRAND_FACTS_JSON
    facts_path.parent.mkdir(parents=True, exist_ok=True)
    facts_payload = {
        "title": "品牌事实库",
        "fields": [
            {
                "field_title": "可对外使用",
                "property_single_select": {
                    "options": [
                        {"id": "1", "text": "是"},
                        {"id": "2", "text": '[{"text": "需复核"}]'},
                    ]
                },
            },
            {
                "field_title": "来源状态",
                "property_single_select": {
                    "options": [
                        {"id": "3", "text": "客户确认"},
                        {"id": "4", "text": '[{"text": "待确认"}]'},
                    ]
                },
            },
        ],
        "records": [
            {
                "record_id": "KNF5h7",
                "values": {
                    "事实": [{"text": "品牌宗旨：为客户提供终身理财保障及建构健康生活；品牌 essence = Optimism"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Brand foundation elements"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "9JKjcu",
                "values": {
                    "事实": [{"text": "扎根香港逾 130 年"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p5-6"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "l42gfD",
                "values": {
                    "事实": [{"text": "1892 年始于加拿大；香港首间跨国人寿保险公司"}],
                    "可对外使用": [{"text": '[{"text": "需复核"}]'}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p5-6"}],
                    "来源状态": [{"text": '[{"text": "待确认"}]'}],
                },
            },
            {
                "record_id": "HgEVyY",
                "values": {
                    "事实": [{"text": "每七个香港人有一个永明客户"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p5-6"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "hYBPbw",
                "values": {
                    "事实": [{"text": "2026-03 标普全球评级由 AA- 上调至 AA（展望稳定）"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p14"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "TcmxQ5",
                "values": {
                    "事实": [{"text": "全港第三大强积金服务商"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p14"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "KiRLPg",
                "values": {
                    "事实": [{"text": "连续两度获选香港特区政府强积金供应商；过去 10 年强积金资产净值累积增长第一"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p5-6"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "PPFXHm",
                "values": {
                    "事实": [{"text": "CVP 主张：「穿越世代，守护家业」"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "0805 媒体发布 FINAL"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "BS4Jwg",
                "values": {
                    "事实": [{"text": "The Big Bounce：冠名赞助全球最大型弹跳体验世界巡回香港站"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "Corporate Brochure 2026.09 p14"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
            {
                "record_id": "neOmgP",
                "values": {
                    "事实": [{"text": "谷爱凌 Talking Angles：Panel 5 问 Mel 主持"}],
                    "可对外使用": [{"text": "需复核"}],
                    "来源": [{"text": "Proposed Talking Angles"}],
                    "来源状态": [{"text": "待确认"}],
                },
            },
            {
                "record_id": "YVySOr",
                "values": {
                    "事实": [{"text": "禁止暗示谷爱凌为代言人；权益上限 9 张官方活动照 + 3 段嘉宾出镜视频；素材传播硬截止 11/27"}],
                    "可对外使用": [{"text": "是"}],
                    "来源": [{"text": "SourceLog_SunLife_EileenGu1113_20261023_v2"}],
                    "来源状态": [{"text": "客户确认"}],
                },
            },
        ],
    }
    facts_path.write_text(json.dumps(facts_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. sheet_发布检查清单.json + 合规红线与话术.md + design.md
    checklist_path = root / mod.REL_CHECKLIST_JSON
    checklist_payload = {
        "title": "发布检查清单",
        "records": [
            {
                "record_id": "c1",
                "values": {
                    "检查项": [{"text": "封面 3:4，无水印与外链"}],
                    "类别": [{"text": "平台发布"}],
                },
            },
            {
                "record_id": "c2",
                "values": {
                    "检查项": [{"text": "分红 / 红利已标注「非保证」及投资表现说明"}],
                    "类别": [{"text": "保险合规"}],
                },
            },
            {
                "record_id": "c3",
                "values": {
                    "检查项": [{"text": "Logo 用原始文件，未拉伸 / 裁切 / 改色，净空足够"}],
                    "类别": [{"text": "品牌视觉"}],
                },
            },
        ],
    }
    checklist_path.write_text(
        json.dumps(checklist_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    comp_path = root / mod.REL_COMPLIANCE_MD
    comp_path.write_text("# 合规红线与话术\n- 不出现「保证」「最」「第一」「稳赚」「零风险」\n", encoding="utf-8")

    design_path = root / mod.REL_DESIGN_MD
    design_path.write_text(
        "# Sunlife 品牌设计与制作准则\n\n## 7. 品牌名称与写作规范\n- 英文写 Sunlife，Client 首字母大写。\n",
        encoding="utf-8",
    )

    # 3. Skills (optional for fallback test)
    if include_skills:
        voice_skill = root / mod.REL_VOICE_SKILL
        voice_skill.parent.mkdir(parents=True, exist_ok=True)
        voice_skill.write_text(
            "---\nname: sunlife-brand-voice\n---\n# Sun Life 品牌语言\n"
            "参考 `01_Client_Materials/Brand Guide_New/`（2026-12-01 Brand Central）与 [design.md](../../../design.md)。\n"
            "合规见（`08_RedNote/09_tracking/合规红线与话术.md`）。\n"
            "详见 [精选对照示例与来源](references/examples.md)。\n",
            encoding="utf-8",
        )
        voice_examples = root / mod.REL_VOICE_EXAMPLES
        voice_examples.parent.mkdir(parents=True, exist_ok=True)
        voice_examples.write_text(
            "# Sun Life Brand Voice 精选对照示例与来源\n\n"
            "## 3. 跨境医疗\n"
            "把香港顶尖医院与大湾区及内地合作医疗网络接在一起。\n\n"
            "---\n\n"
            "## 核心依据与回查入口\n\n"
            "| 依据 | 路径 |\n|---|---|\n"
            "| 底稿 | `/Users/mikawang/Documents/Obsidian/secret.md` |\n",
            encoding="utf-8",
        )

        qc_skill = root / mod.REL_QC_SKILL
        qc_skill.parent.mkdir(parents=True, exist_ok=True)
        qc_skill.write_text(
            "---\nname: sunlife-social-content-qc\n---\n# Sun Life 小红书内容 QC\n"
            "- 在 Sun Life 工作区优先从当前工作流 README 与 `01_Client_Materials/` 找资料，参见 [案例与来源](references/review-evidence.md)。\n"
            "- 核对主体与事实。\n",
            encoding="utf-8",
        )
        qc_ev = root / mod.REL_QC_EVIDENCE
        qc_ev.parent.mkdir(parents=True, exist_ok=True)
        qc_ev.write_text(
            "# 案例与来源\n\n"
            "- Joanna 11 月 3 日邮件给了模板。\n"
            "- Tanya 11 月 11 日送审稿，Mel 主持。\n"
            "- KOL 案例：Joyce、Eason、小明说金融、团圆姐姐。\n",
            encoding="utf-8",
        )

    # 4. PocketCard + Training Workshop
    pocket_path = root / mod.REL_POCKET_CARD
    pocket_path.parent.mkdir(parents=True, exist_ok=True)
    pocket_path.write_text(
        "# 永明内容编辑口袋速查卡（2 页随身版）\n\n"
        "五大官方栏目：`家业有明方`、`保障有明解`、`思考有明见`、`时间有明迹`、`新事有明讯`。\n",
        encoding="utf-8",
    )

    training_path = root / mod.REL_TRAINING_WORKSHOP
    training_path.write_text(
        "# 工作坊教材\n"
        "> 目标受众：Annie、Tina、Tanya、Alice、华生、Maggie；全年 195 篇 KPI。\n\n"
        "### 1.2 永明在港险赛道里的真实身位（10 min）\n\n"
        "| 品牌 | 印象 | 永明底色 | 提醒 |\n|---|---|---|---|\n"
        "| **友邦（AIA）** | 大众温情 | 1865 加拿大创立 | 避开催泪 |\n\n"
        "### 2.3 现场拆稿：Before / After（15 min）\n\n"
        "| 组别 | Before | After | 原因 |\n|---|---|---|---|\n"
        "| 对照 1 | 庆祝 135 周年 | 《百年前》（`p36_family_19children.jpg`） | 具体 |\n\n"
        "### 3.1 五大内容来源采编地图（25 min）\n\n"
        "| 来源 | 栏目 | 动作 |\n|---|---|---|\n"
        "| ③ 书籍 | 思考有明见 | 外部写手（Maggie）或资深文案转成 6 页图卡 |\n\n"
        "> **给团队的减压实话（产能切分）**：全年 195 篇由 Maggie 协同完成。\n\n"
        "### 3.2 好问题 vs 坏问题（10 min）\n"
        "- 好问题：最常踩的认知误区是什么？\n\n"
        "### 3.3 视觉与格式基本功校准（10 min）\n"
        "- 对齐客户最新审美品味（12/16 评审同步）：禁用文件夹套路。\n",
        encoding="utf-8",
    )

    # 5. 5 Demo notes + Prototypes v2 (for 新事有明讯)
    demos_path = root / mod.REL_DEMOS_5
    demos_path.parent.mkdir(parents=True, exist_ok=True)
    demos_path.write_text(
        "# 小红书「家庭财富刊物」· 5 篇季度 Demo 内部审阅稿\n\n"
        "> **文档定位**：对应[主案 P38](../build/deck_shell.html#p36-family-demos) 和 "
        "[P39](../build/deck_shell.html#p37) 5 篇分期示范笔记的**内部审阅稿，待授权、数据复核与合规审阅**。\n"
        "> 对齐 `08_RedNote/09_tracking/合规红线与话术.md`。\n\n"
        "## Demo 01｜`思考有明见`\n示例正文 01。\n\n"
        "## Demo 02｜`家业有明方`\n示例正文 02。\n\n"
        "## Demo 03｜`时间有明迹`\n基于 `research/04_xhs_family_keepsakes_20261213.html` 调研结论。\n\n"
        "## Demo 04｜`保障有明解`\n"
        "极简时间刻度线（1865 创立于加拿大 → 深耕香港与亚洲逾 135 年 → 陪伴今天跨城生活的中国家庭）。\n\n"
        "## Demo 05｜思考有明见\n示例正文 05。\n\n"
        "## 全篇 5 篇上线前品牌与合规自检清单（内部自检，非发布批准）\n| 项 | 结果 |\n|---|---|\n| 禁词 | 待复核 |\n",
        encoding="utf-8",
    )

    proto_v2_path = root / mod.REL_PROTOTYPES_V2
    proto_v2_path.parent.mkdir(parents=True, exist_ok=True)
    proto_v2_path.write_text(
        "# 原型 V2\n\n"
        "## 文章二｜`新事有明讯`（形态 B：独立读物田野手记，重构教育展报道）\n\n"
        "### 1. 小红书标题方案\n- **首选标题**：`香港教育展散场后，父母笔记里高频出现的 3 个词`\n\n"
        "### 2. 正文\nSun Life 永明现场观察。不构成具体金融产品要约或收益保证。\n\n"
        "### 5. 逐页脚本（`proto2_field_journal/p2_01` – `p2_06`，告别占位符）\n"
        "| 页 | 文案（供 `image_gen` 创作锁定） |\n|---|---|\n"
        "| P05 | 中央标尺：`135年长期陪伴` |\n",
        encoding="utf-8",
    )

    # 6. posts.json (dict shape like real file)
    posts_path = root / mod.REL_POSTS_JSON
    posts_path.parent.mkdir(parents=True, exist_ok=True)
    posts_payload = {
        "schema": 1,
        "account": {"name": "香港永明金融", "user_id": "65bcbb47000000000903faaf"},
        "updated_at": "2026-12-16T21:33:04+08:00",
        "posts": {
            "id_1": {
                "id": "id_1",
                "title": "AI时代，什么才是留给孩子的底气",
                "publish_date": "2026-10-02",
                "content_type": "图文",
                "content_attr": "Campaign 活动",
                "content_line": "现场直击",
                "tags": ["t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8"],
                "likes": 120,
                "collects": 35,
                "comments": 5,
                "shares": 12,
                "total_interact": 172,
                "status": "已定格",
                "desc": "第一段正文内容非常丰富，用于测试八十字截断功能，超过八十个汉字的时候应该被干净截断并且去掉所有的话题标签信息，确保输出紧凑整洁无多余内容以及制表符换行符测试。 #SunLife永明[话题]# #标签二[话题]#",
                "note": "内部补录日志：原计划标题 930罗振宇活动 绝对不能导出",
                "local_dir": "posts/2026-10/secret_local_dir",
                "media_files": ["01.webp", "02.webp"],
                "frozen_snapshot": "数据定格快照 不应导出",
                "xhs_url": "https://www.xiaohongshu.com/explore/id_1",
            },
            "id_2": {
                "id": "id_2",
                "title": "百年历史保单故事",
                "publish_date": "2026-10-14",
                "content_type": "视频",
                "content_attr": "BAU 常青",
                "content_line": "时间博物馆",
                "tags": ["时间博物馆", "SunLife永明"],
                "likes": 80,
                "collects": 20,
                "comments": 2,
                "shares": 6,
                "total_interact": 108,
                "status": "追踪中",
                "desc": "1880 年推出首张无地域界限保单。",
                "note": "内部备注",
                "local_dir": "posts/2026-10/dir2",
                "media_files": ["01.mp4"],
                "frozen_snapshot": "",
            },
        },
    }
    posts_path.write_text(json.dumps(posts_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 7. HNW synthesis
    synth_path = root / mod.REL_HNW_SYNTHESIS
    synth_path.parent.mkdir(parents=True, exist_ok=True)
    synth_path.write_text(
        "# 中国高净值家庭洞察\n\n"
        "香港登顶全球最大跨境财富中心（BCG 2026）；未启动规划者中 59% 未考虑如何着手规划。\n",
        encoding="utf-8",
    )

    return root


def test_fact_sheet_deterministic_fixes_and_corrupted_json_cleanup(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, manifest = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    facts_md = files["01_brand_facts_verified.md"]
    flags = manifest["source_audit_flags"]

    # #3 l42gfD fixed (1865 Montreal founding, Toronto global HQ)
    assert (
        "1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；"
        "1892 年扎根香港（香港首间跨国人寿保险公司，2027 年入港 135 周年）"
    ) in facts_md
    assert "l42gfD" in flags["fact_sheet_fixed_records"]

    # #5 hYBPbw explicitly scopes S&P AA rating to 香港永明金融有限公司
    assert "香港永明金融有限公司（Sun Life Hong Kong Limited）获标普全球评级 AA" in facts_md

    # #7 KiRLPg split
    assert "KiRLPg-A" in facts_md
    assert "连续两度获选香港特区政府强积金供应商" in facts_md
    assert "KiRLPg-B" in facts_md
    assert "禁止直出小红书" in facts_md
    assert "增长位居市场前列" in facts_md
    assert "KiRLPg" in flags["fact_sheet_split_records"]

    # #9 BS4Jwg and #10 neOmgP dropped
    assert "The Big Bounce" not in facts_md
    assert "Talking Angles" not in facts_md
    assert "Mel" not in facts_md
    assert set(flags["fact_sheet_dropped_records"]) == {"BS4Jwg", "neOmgP"}

    # #11 YVySOr converted to expired-rights redline
    assert "谷爱凌活动权益已于 2026-11-27 过期，严禁新稿使用其素材或暗示代言" in facts_md
    assert "YVySOr" in flags["fact_sheet_expired_redline_records"]

    # Corrupted WeCom JSON artifacts cleaned (schema options + cell values)
    assert '[{"text":' not in facts_md
    assert flags["corrupted_wecom_json_cleaned"] >= 2

    # Verified 2026 benchmarks & denominator rules appended
    for expected in [
        "1.60 万亿加元",
        "8.83 万亿港元",
        "香港永明金融有限公司（Sun Life Hong Kong Limited）",
        "2026-03 由 AA- 上调",
        "56 岁",
        "2.9 万亿美元",
        "位居全球前列",
        "39 岁",
        "97%",
        "56%",
        "52%",
        "59%",
        "77%",
        "不含中国内地",
        "n=600",
        "47%",
        "44%",
        "n=102",
        "42%",
    ]:
        assert expected in facts_md, f"Missing benchmark token: {expected}"


def test_compliance_redlines_merges_checklist_expiry_and_design_rules(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, _ = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    comp_md = files["02_compliance_redlines.md"]

    assert "谷爱凌活动权益永久过期红线" in comp_md
    assert "2026-11-27" in comp_md
    assert "China-HK" in comp_md
    assert "Sun Dot" in comp_md
    assert "Making life brighter" in comp_md
    assert "`Client`" in comp_md
    assert "Agenda" in comp_md and "Giovanni" in comp_md
    assert "life claims" in comp_md
    assert "封面 3:4，无水印与外链" in comp_md


def test_brand_voice_sanitization_and_graceful_fallback(tmp_path: Path) -> None:
    # Case 1: with synced skill files
    src_full = _create_synthetic_source_tree(tmp_path / "src_full", include_skills=True)
    files_full, manifest_full = mod.build_internal_kb(src_full, as_of_date=date(2026, 12, 17))
    voice_md = files_full["03_brand_voice.md"]
    assert "/Users/mikawang/" not in voice_md
    assert "核心依据与回查入口" not in voice_md
    assert "../../../design.md" not in voice_md
    assert "优质/知名医院" in voice_md
    assert manifest_full["source_audit_flags"]["skill_fallbacks_used"] == []

    # Case 2: missing skill files -> graceful fallback
    src_min = _create_synthetic_source_tree(tmp_path / "src_min", include_skills=False)
    files_min, manifest_min = mod.build_internal_kb(src_min, as_of_date=date(2026, 12, 17))
    assert "降级基线" in files_min["03_brand_voice.md"]
    assert "降级基线" in files_min["05_qc_rubric.md"]
    assert str(mod.REL_VOICE_SKILL) in manifest_min["source_audit_flags"]["skill_fallbacks_used"]
    assert str(mod.REL_QC_SKILL) in manifest_min["source_audit_flags"]["skill_fallbacks_used"]


def test_editorial_positioning_strips_internal_names_and_195_kpi(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, _ = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    pos_md = files["04_editorial_positioning_5columns.md"]

    assert "友邦（AIA）" in pos_md
    assert "外部专业写手或资深编辑" in pos_md
    assert "p36_family_19children.jpg" not in pos_md
    for forbidden in ["Annie", "Tina", "Tanya", "Alice", "华生", "Maggie", "195"]:
        assert forbidden not in pos_md


def test_founding_city_montreal_auto_sanitizer_and_sp_entity(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    # Inject stale Toronto founding text into PocketCard & Training while keeping a warning example
    pocket = src / mod.REL_POCKET_CARD
    pocket.write_text(
        "# 永明内容编辑口袋速查卡（2 页随身版）\n\n"
        "| 维度 | 口径 | 常见错误 |\n|---|---|---|\n"
        "| 创立 | **1865 年创立于加拿大多伦多**（逾 160 年） | ❌ 误写成“1865 年创立于多伦多” |\n",
        encoding="utf-8",
    )
    training = src / mod.REL_TRAINING_WORKSHOP
    training.write_text(
        "### 1.2 竞品身位（10 min）\n"
        "| 品牌 | 底色 |\n|---|---|\n"
        "| 友邦 | **1865 加拿大多伦多创立（逾 160 年）** |\n",
        encoding="utf-8",
    )

    files, _ = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    pos_md = files["04_editorial_positioning_5columns.md"]
    facts_md = files["01_brand_facts_verified.md"]

    # Stale Toronto founding assertions auto-corrected to Montreal + Toronto global HQ
    assert "**1865 年创立于加拿大蒙特利尔**（逾 160 年，现全球总部位于多伦多）" in pos_md
    assert "1865 加拿大蒙特利尔创立（逾 160 年，现全球总部位于多伦多）" in pos_md
    # Warning example in the "常见错误" column is preserved intact
    assert "误写成“1865 年创立于多伦多”" in pos_md
    # S&P AA rating explicitly names 香港永明金融有限公司
    assert "香港永明金融有限公司（Sun Life Hong Kong Limited）" in facts_md


def test_qc_rubric_internal_fenced_vs_external_anonymized(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, manifest = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    internal_qc = files["05_qc_rubric.md"]

    assert mod.INTERNAL_QC_HEADING in internal_qc
    assert "Joanna" in internal_qc
    assert "小明说金融" in internal_qc

    ext_files, _ = mod.build_external_pack(
        files,
        source_dir=src,
        as_of_date=date(2026, 12, 17),
        internal_audit_flags=manifest["source_audit_flags"],
    )
    ext_qc = ext_files["05_qc_rubric.md"]
    assert "实务审稿校准七原则" in ext_qc
    assert mod.INTERNAL_QC_HEADING not in ext_qc
    for name in ["Joanna", "Tanya", "Mel", "Joyce", "Eason", "小明说金融", "团圆姐姐"]:
        assert name not in ext_qc


def test_column_demos_135_to_130_fix_deck_link_strip_and_all_5_columns(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")

    # Before 2027-02-22: auto-fix `逾 135 年` -> `逾 130 年`
    files_pre, manifest_pre = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    demos_pre = files_pre["06_column_demos_sanitized.md"]
    assert "逾 135 年" not in demos_pre
    assert "逾 130 年" in demos_pre
    assert manifest_pre["source_audit_flags"]["demo_135_to_130_fixes"] == 1
    assert "deck_shell.html" not in demos_pre
    assert "内部审阅稿" not in demos_pre
    assert "image_gen" not in demos_pre
    for col in ["家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯"]:
        assert col in demos_pre

    # On/after 2027-02-22: keep `逾 135 年`
    files_post, manifest_post = mod.build_internal_kb(src, as_of_date=date(2027, 2, 22))
    assert "逾 135 年" in files_post["06_column_demos_sanitized.md"]
    assert manifest_post["source_audit_flags"]["demo_135_to_130_fixes"] == 0


def test_posts_published_summary_strict_whitelist_and_legacy_line_rename(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, manifest = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    summary = json.loads(files["07_posts_published_summary.json"])

    assert summary["post_count"] == 2
    assert manifest["source_audit_flags"]["posts_published_count"] == 2
    # Sorted descending by date
    assert summary["posts"][0]["date"] == "2026-10-14"
    assert summary["posts"][1]["date"] == "2026-10-02"

    expected_keys = {
        "date",
        "title",
        "content_type",
        "attr",
        "tags",
        "likes",
        "collects",
        "comments",
        "shares",
        "total_interact",
        "status",
        "lead_80c",
        "legacy_line",
        "collect_like_ratio",
        "share_like_ratio",
        "traffic_signal",
    }
    for post in summary["posts"]:
        assert set(post.keys()) == expected_keys
        assert len(post["tags"]) <= 6
        assert len(post["lead_80c"]) <= 80
        for stripped in ["note", "local_dir", "media_files", "frozen_snapshot", "content_line"]:
            assert stripped not in post

    post_oct02 = summary["posts"][1]
    assert post_oct02["legacy_line"] == "现场直击"
    assert "[话题]" not in post_oct02["lead_80c"]
    assert "930罗振宇活动" not in files["07_posts_published_summary.json"]
    assert "secret_local_dir" not in files["07_posts_published_summary.json"]


def test_hnw_strategy_synthesis_has_inline_lint_banner(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    files, _ = mod.build_internal_kb(src, as_of_date=date(2026, 12, 17))
    synth = files["08_hnw_strategy_synthesis.md"]
    assert "INTERNAL STRATEGY REFERENCE" in synth
    assert "全球最大" in synth
    assert "位居全球前列" in synth


@pytest.mark.parametrize(
    ("bad_text", "expected_rule"),
    [
        ("api_key = sk-projAbCdEfGhIj1234", "SECRET_API_KEY"),
        ("export DMXAPI_KEY=foo", "SECRET_DMXAPI"),
        ("-----BEGIN RSA PRIVATE KEY-----", "SECRET_PRIVATE_KEY"),
        ("附件：2027 年度报价单与含税总价明细", "COMMERCIAL_PRICING_SOW"),
        ("SOW 金额及付款节点见表", "COMMERCIAL_PRICING_SOW"),
        ("手动录音整理 🎙️", "RAW_MEETING_TRANSCRIPT"),
        ("路径：/Users/mikawang/Documents/Obsidian/test.md", "LOCAL_MACOS_USER_PATH"),
    ],
)
def test_leak_scanner_internal_blocks_forbidden_patterns(
    bad_text: str, expected_rule: str
) -> None:
    findings = mod.scan_for_leaks({"01_brand_facts_verified.md": bad_text}, mode="internal")
    assert findings
    assert any(f.rule_id == expected_rule for f in findings)


@pytest.mark.parametrize(
    ("bad_text", "expected_rule"),
    [
        ("Annie 和 Tina 确认了排版", "EXTERNAL_INTERNAL_NAME_EN"),
        ("客户 Joanna 与 Mel 参与主持", "EXTERNAL_INTERNAL_NAME_EN"),
        ("KOL 名单含 Joyce、Eason", "EXTERNAL_INTERNAL_NAME_EN"),
        ("外包写手 Maggie 负责初稿", "EXTERNAL_INTERNAL_NAME_EN"),
        ("华生、佳佳、小明说金融、团圆姐姐", "EXTERNAL_INTERNAL_NAME_CN"),
        ("2027 全年 195 篇目标", "EXTERNAL_KPI_195"),
    ],
)
def test_leak_scanner_external_blocks_internal_names_and_kpi(
    bad_text: str, expected_rule: str
) -> None:
    findings = mod.scan_for_leaks({"04_editorial_positioning_5columns.md": bad_text}, mode="external")
    assert findings
    assert any(f.rule_id == expected_rule for f in findings)


def test_leak_scanner_external_blocks_forbidden_files() -> None:
    findings = mod.scan_for_leaks(
        {
            "07_posts_published_summary.json": "{}",
            "08_hnw_strategy_synthesis.md": "# internal",
        },
        mode="external",
    )
    assert len(findings) == 2
    assert all(f.rule_id == "EXTERNAL_FORBIDDEN_FILE" for f in findings)


def test_cli_fail_closed_refuses_write_on_leak(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    # Inject a forbidden commercial pricing string into PocketCard
    pocket = src / mod.REL_POCKET_CARD
    pocket.write_text(pocket.read_text(encoding="utf-8") + "\n内部报价单含税总价 500,000\n", encoding="utf-8")

    out_dir = tmp_path / "out_kb"
    ext_zip = tmp_path / "ext_pack.zip"
    rc = mod.main(
        [
            "--source-dir",
            str(src),
            "--output-dir",
            str(out_dir),
            "--export-external-pack",
            str(ext_zip),
            "--as-of-date",
            "2026-12-17",
        ]
    )
    assert rc == 2
    assert not out_dir.exists()
    assert not ext_zip.exists()


def test_cli_dry_run_and_full_export_with_manifest_sha256_and_external_packs(
    tmp_path: Path,
) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    out_dir = tmp_path / "sunlife_agent_kb"
    ext_zip = tmp_path / "external_pack.zip"
    ext_dir = tmp_path / "external_pack_dir"

    # 1. Dry run writes nothing
    rc_dry = mod.main(
        [
            "--source-dir",
            str(src),
            "--output-dir",
            str(out_dir),
            "--export-external-pack",
            str(ext_zip),
            "--dry-run",
            "--as-of-date",
            "2026-12-17",
        ]
    )
    assert rc_dry == 0
    assert not out_dir.exists()
    assert not ext_zip.exists()

    # 2. Full export + external zip
    rc_write = mod.main(
        [
            "--source-dir",
            str(src),
            "--output-dir",
            str(out_dir),
            "--export-external-pack",
            str(ext_zip),
            "--as-of-date",
            "2026-12-17",
        ]
    )
    assert rc_write == 0
    assert out_dir.is_dir()
    assert ext_zip.is_file()

    # Verify manifest SHA-256 and byte sizes match files on disk
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "1.0"
    assert manifest["pack_type"] == "internal_kb"
    assert manifest["totals"]["file_count"] == 9
    assert manifest["source_audit_flags"]["leak_scan_passed"] is True

    for entry in manifest["files"]:
        fpath = out_dir / entry["filename"]
        assert fpath.is_file()
        raw_bytes = fpath.read_bytes()
        assert len(raw_bytes) == entry["bytes"]
        assert hashlib.sha256(raw_bytes).hexdigest() == entry["sha256"]
        assert entry["estimated_tokens"] > 0

    # Verify external zip contents and external leak scan cleanliness
    with zipfile.ZipFile(ext_zip, "r") as zf:
        names = sorted(zf.namelist())
        expected_names = sorted(
            f"sunlife_external_brief_pack/{fn}"
            for fn in (*mod.EXTERNAL_PACK_ALLOWED_FILES, "manifest.json")
        )
        assert names == expected_names
        extracted = {
            Path(name).name: zf.read(name).decode("utf-8")
            for name in names
        }
        assert mod.scan_for_leaks(extracted, mode="external") == []
        ext_manifest = json.loads(extracted["manifest.json"])
        assert ext_manifest["pack_type"] == "external_brief_pack"
        assert ext_manifest["totals"]["file_count"] == 6

    # 3. Also test directory-mode external pack
    rc_dir = mod.main(
        [
            "--source-dir",
            str(src),
            "--output-dir",
            str(out_dir),
            "--export-external-pack",
            str(ext_dir),
            "--as-of-date",
            "2026-12-17",
        ]
    )
    assert rc_dir == 0
    assert (ext_dir / "manifest.json").is_file()
    assert not (ext_dir / "07_posts_published_summary.json").exists()
    assert not (ext_dir / "08_hnw_strategy_synthesis.md").exists()


def test_push_kb_atomic_command_construction_and_fail_closed(tmp_path: Path) -> None:
    src = _create_synthetic_source_tree(tmp_path / "src")
    out_dir = tmp_path / "staged_kb"
    assert mod.main(["--source-dir", str(src), "--output-dir", str(out_dir)]) == 0

    # Verify atomic rsync + mv swap commands with mocked subprocess.run (zero network)
    with patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=0)) as mock_run:
        mod.push_kb_atomic(out_dir)
        assert mock_run.call_count == 2
        rsync_cmd = mock_run.call_args_list[0].args[0]
        ssh_cmd = mock_run.call_args_list[1].args[0]
        assert rsync_cmd[0] == "rsync"
        assert "--delete" in rsync_cmd
        assert any("macmini_tencent" in arg for arg in rsync_cmd)
        assert any("ubuntu@111.229.166.6:/home/ubuntu/sunlife_agent_kb.staging." in arg for arg in rsync_cmd)
        assert ssh_cmd[0] == "ssh"
        assert "ubuntu@111.229.166.6" in ssh_cmd
        assert "mv '/home/ubuntu/sunlife_agent_kb.staging." in ssh_cmd[-1]

    # Tamper a file with a secret -> push_kb_atomic MUST fail closed before calling subprocess
    (out_dir / "01_brand_facts_verified.md").write_text("leaked sk-1234567890abcdef", encoding="utf-8")
    with patch.object(mod.subprocess, "run") as mock_run_blocked:
        with pytest.raises(mod.LeakScanError):
            mod.push_kb_atomic(out_dir)
        mock_run_blocked.assert_not_called()
