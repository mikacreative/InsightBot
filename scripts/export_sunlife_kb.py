#!/usr/bin/env python3
"""Sanitized local-to-cloud Knowledge Base export pipeline for Sun Life Content Studio.

Generates ONE clean, authoritative internal-team knowledge base (`sunlife_agent_kb/`)
from read-only local Sun Life domain assets, with:
- Deterministic fact-sheet corrections & corrupted WeCom JSON cleanup
- Compliance redline & Brand Central 2026-12-01 consolidation
- Sanitized brand voice, 5-column positioning, QC rubric, and 5-column full demos
- Strict `posts.json` field-whitelist stripping
- Fail-closed leak scanner (internal KB & anonymized external brief pack modes)
- Optional `--export-external-pack <dir_or_zip>` for freelance writer handoff
- Optional `--push` atomic rsync + remote mv swap (ONLY when explicitly invoked)

NEVER modifies `--source-dir`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
ANNIVERSARY_135_DATE = date(2027, 2, 22)
EILEEN_GU_EXPIRY_DATE = "2026-11-27"

DEFAULT_SOURCE_DIR = Path("/Volumes/Elements/Work/Sun Life")
DEFAULT_OUTPUT_DIR = Path("~/.local/state/insightbot-adaptive/kb_staging/sunlife_agent_kb")
DEFAULT_SNAPSHOTS_PATH = Path("~/.local/state/insightbot-adaptive/slhk_daily_snapshots.jsonl")
DEFAULT_SSH_KEY = Path("~/.ssh/macmini_tencent")
DEFAULT_REMOTE_HOST = "ubuntu@111.229.166.6"
DEFAULT_REMOTE_DIR = "/home/ubuntu/sunlife_agent_kb"

INTERNAL_QC_START_MARKER = "<!-- INTERNAL_QC_CALIBRATION_START -->"
INTERNAL_QC_END_MARKER = "<!-- INTERNAL_QC_CALIBRATION_END -->"
INTERNAL_QC_HEADING = (
    "## 内部历史审稿校准参考（仅供内部 QC 对齐，严禁在对外成稿中引用具体人名或 KOL 名）"
)

EXTERNAL_PACK_ALLOWED_FILES = (
    "01_brand_facts_verified.md",
    "02_compliance_redlines.md",
    "03_brand_voice.md",
    "04_editorial_positioning_5columns.md",
    "05_qc_rubric.md",
    "06_column_demos_sanitized.md",
)

POSTS_STRIPPED_FIELDS = (
    "note",
    "local_dir",
    "media_files",
    "frozen_snapshot",
    "xhs_url",
    "desc",
    "publish_ms",
    "tracking_deadline",
    "last_refreshed",
    "content_line",
)

# Relative source paths under `--source-dir`
REL_BRAND_FACTS_JSON = Path("08_RedNote/09_tracking/wecom_export_20261204/sheet_品牌事实库.json")
REL_CHECKLIST_JSON = Path("08_RedNote/09_tracking/wecom_export_20261204/sheet_发布检查清单.json")
REL_COMPLIANCE_MD = Path("08_RedNote/09_tracking/合规红线与话术.md")
REL_DESIGN_MD = Path("design.md")
REL_VOICE_SKILL = Path("08_RedNote/01_plan/agent_kb_sources/sunlife-brand-voice/SKILL.md")
REL_VOICE_EXAMPLES = Path(
    "08_RedNote/01_plan/agent_kb_sources/sunlife-brand-voice/references/examples.md"
)
REL_QC_SKILL = Path("08_RedNote/01_plan/agent_kb_sources/sunlife-social-content-qc/SKILL.md")
REL_QC_EVIDENCE = Path(
    "08_RedNote/01_plan/agent_kb_sources/sunlife-social-content-qc/references/review-evidence.md"
)
REL_POCKET_CARD = Path(
    "08_RedNote/01_plan/Team_Training_202612/PocketCard_SunLife_EditorialQuickRef_20261217_v1.md"
)
REL_TRAINING_WORKSHOP = Path(
    "08_RedNote/01_plan/Team_Training_202612/Training_SunLife_TeamContentWorkshop_20261217_v1.md"
)
REL_DEMOS_5 = Path("03_Projects/11_135_Campaign/src/09_xhs_5_demo_notes_full.md")
REL_PROTOTYPES_V2 = Path(
    "08_RedNote/01_plan/prototypes_v2_editorial_20261209/Copy_SunLife_XHSPrototypes_20261209.md"
)
REL_PROTOTYPES_V3 = Path(
    "08_RedNote/01_plan/prototypes_v3_all5pillars_20261210/Copy_SunLife_XHSAll5Pillars_20261210.md"
)
REL_POSTS_JSON = Path("08_RedNote/09_tracking/posts.json")
REL_GOLDEN_POSTS_YAML = Path("08_RedNote/01_plan/agent_kb_sources/golden_posts_2027.yaml")
REL_HNW_SYNTHESIS = Path(
    "03_Projects/11_135_Campaign/research/02_hnw_legacy_insights_synthesis_20261213.md"
)

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


@dataclass(frozen=True)
class LeakFinding:
    filename: str
    rule_id: str
    severity: str
    line: int
    match: str
    snippet: str


class LeakScanError(RuntimeError):
    """Raised when fail-closed leak scanning detects forbidden content."""

    def __init__(self, mode: str, findings: list[LeakFinding]) -> None:
        self.mode = mode
        self.findings = findings
        summary = "; ".join(
            f"{f.filename}:{f.line} [{f.rule_id}] matched {f.match!r}" for f in findings[:10]
        )
        super().__init__(f"Leak scan ({mode}) failed with {len(findings)} finding(s): {summary}")


# Fail-closed leak patterns
INTERNAL_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "SECRET_API_KEY",
        re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"),
    ),
    (
        "SECRET_DMXAPI",
        re.compile(r"\bDMXAPI(?:_KEY)?\b", re.IGNORECASE),
    ),
    (
        "SECRET_PRIVATE_KEY",
        re.compile(r"BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY"),
    ),
    (
        "SECRET_GENERIC_TOKEN",
        re.compile(r"(?:API_KEY|SECRET_KEY|ACCESS_TOKEN)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{8,}"),
    ),
    (
        "COMMERCIAL_PRICING_SOW",
        re.compile(r"(?:报价单|含税总价|未税总价|SOW\s*金额|付款节点|合同总价|外采报价)"),
    ),
    (
        "RAW_MEETING_TRANSCRIPT",
        re.compile(r"(?:手动录音|🎙️?|逐字稿原件|语音转文字原件)"),
    ),
    (
        "LOCAL_MACOS_USER_PATH",
        re.compile(r"/Users/(?:mikawang|[A-Za-z0-9._-]+)/"),
    ),
)

EXTERNAL_EXTRA_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "EXTERNAL_INTERNAL_NAME_EN",
        re.compile(
            r"(?<![A-Za-z])(?:Annie|Tina|Tanya|Alice|Maggie|Roger|Joanna|Mel|Joyce|Eason|Mika|JC)(?![A-Za-z])"
        ),
    ),
    (
        "EXTERNAL_INTERNAL_NAME_CN",
        re.compile(r"(?:华生|佳佳|小明说金融|团圆姐姐)"),
    ),
    (
        "EXTERNAL_KPI_195",
        re.compile(r"(?<!\d)195(?!\d)"),
    ),
)


def estimate_tokens(text: str) -> int:
    """Estimate LLM tokens using a CJK-aware heuristic."""
    if not text:
        return 0
    cjk_count = len(CJK_RE.findall(text))
    non_cjk_count = len(text) - cjk_count
    return max(1, int(round(cjk_count * 0.70 + non_cjk_count * 0.25)))


def strip_yaml_frontmatter(text: str) -> str:
    """Remove leading YAML frontmatter (`--- ... ---`) if present."""
    if text.startswith("---\n") or text.startswith("---\r\n"):
        match = re.match(r"^---\r?\n.*?\r?\n---\r?\n*", text, flags=re.DOTALL)
        if match:
            return text[match.end() :]
    return text


def _unwrap_corrupted_json_string(raw: str) -> tuple[str, int]:
    """Unwrap corrupted WeCom JSON strings such as '[{\"text\": \"需复核\"}]'."""
    cleaned = raw.strip()
    fixes = 0
    for _ in range(3):
        if cleaned.startswith("[{") and cleaned.endswith("}]") and '"text"' in cleaned:
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                break
            if isinstance(parsed, list):
                parts = [
                    str(item.get("text", "")).strip()
                    for item in parsed
                    if isinstance(item, dict) and item.get("text")
                ]
                if parts:
                    cleaned = " / ".join(parts)
                    fixes += 1
                    continue
        break
    return cleaned, fixes


def clean_wecom_field(value: Any) -> tuple[str, int]:
    """Extract readable text from a WeCom SmartSheet field value and clean JSON artifacts."""
    if value is None:
        return "", 0
    total_fixes = 0
    if isinstance(value, str):
        return _unwrap_corrupted_json_string(value)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                raw_text = str(item.get("text", "")).strip()
                if raw_text:
                    unwrapped, fixes = _unwrap_corrupted_json_string(raw_text)
                    total_fixes += fixes
                    if unwrapped:
                        parts.append(unwrapped)
            elif isinstance(item, str) and item.strip():
                unwrapped, fixes = _unwrap_corrupted_json_string(item)
                total_fixes += fixes
                if unwrapped:
                    parts.append(unwrapped)
        return "；".join(parts), total_fixes
    if isinstance(value, dict) and "text" in value:
        return _unwrap_corrupted_json_string(str(value["text"]))
    return str(value).strip(), 0


def _read_optional_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _extract_markdown_section(text: str, heading_prefix: str) -> str | None:
    """Extract a markdown section starting at a heading line until next heading of same/higher level."""
    lines = text.splitlines()
    start_idx: int | None = None
    start_level = 0
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(heading_prefix):
            start_idx = idx
            hashes = len(stripped) - len(stripped.lstrip("#"))
            start_level = hashes
            break
    if start_idx is None:
        return None
    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        stripped = lines[idx].lstrip()
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if hashes <= start_level:
                end_idx = idx
                break
    return "\n".join(lines[start_idx:end_idx]).strip()


def build_brand_facts_verified(source_dir: Path, audit_flags: dict[str, Any]) -> str:
    """Build `01_brand_facts_verified.md` from `sheet_品牌事实库.json` + verified 2026 benchmarks."""
    facts_path = source_dir / REL_BRAND_FACTS_JSON
    if not facts_path.is_file():
        raise FileNotFoundError(f"Required brand facts sheet not found: {facts_path}")

    raw_data = json.loads(facts_path.read_text(encoding="utf-8"))
    corrupted_cleaned = 0

    # Also detect corrupted option definitions in sheet schema metadata for audit visibility
    for field in raw_data.get("fields", []):
        prop = field.get("property_single_select") or {}
        for opt in prop.get("options", []):
            raw_opt = str(opt.get("text", ""))
            _, fixes = _unwrap_corrupted_json_string(raw_opt)
            corrupted_cleaned += fixes

    records = raw_data.get("records", [])
    verified_rows: list[dict[str, str]] = []
    restricted_rows: list[dict[str, str]] = []
    expired_redlines: list[dict[str, str]] = []

    fixed_ids: list[str] = []
    split_ids: list[str] = []
    dropped_ids: list[str] = []
    expired_ids: list[str] = []

    for rec in records:
        rec_id = str(rec.get("record_id", "")).strip()
        vals = rec.get("values") or {}
        fact, f1 = clean_wecom_field(vals.get("事实"))
        usable, f2 = clean_wecom_field(vals.get("可对外使用"))
        source, f3 = clean_wecom_field(vals.get("来源"))
        source_status, f4 = clean_wecom_field(vals.get("来源状态"))
        note, f5 = clean_wecom_field(vals.get("备注"))
        corrupted_cleaned += f1 + f2 + f3 + f4 + f5

        # #9 BS4Jwg (The Big Bounce w/ banned word 最大) & #10 neOmgP (expired Eileen Gu draft)
        if rec_id in {"BS4Jwg", "neOmgP"} or "The Big Bounce" in fact or "Talking Angles" in fact:
            dropped_ids.append(rec_id or fact[:16])
            continue

        # #11 YVySOr -> permanent expired-rights hard redline
        if rec_id == "YVySOr" or ("谷爱凌" in fact and ("代言" in fact or "11/27" in fact)):
            expired_ids.append(rec_id or "YVySOr")
            expired_redlines.append(
                {
                    "id": rec_id or "YVySOr",
                    "rule": (
                        f"谷爱凌活动权益已于 {EILEEN_GU_EXPIRY_DATE} 过期，严禁新稿使用其素材或暗示代言"
                    ),
                    "detail": (
                        "历史活动权益（原上限 9 张官方活动照 + 3 段嘉宾出镜视频，硬截止 2026-11-27）已全部到期失效。"
                        "永久禁止暗示谷爱凌为品牌代言人，且严禁在任何新发布稿件、封面或短视频中复用其活动照片、视频或肖像。"
                    ),
                    "source": source or "SourceLog_SunLife_EileenGu1113_20261023_v2",
                }
            )
            continue

        # #3 l42gfD -> deterministic historical correction (1865 Montreal founding, Toronto global HQ)
        if rec_id == "l42gfD" or re.search(r"1892\s*年始于加拿大", fact):
            fixed_ids.append(rec_id or "l42gfD")
            verified_rows.append(
                {
                    "id": rec_id or "l42gfD",
                    "fact": (
                        "1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；"
                        "1892 年扎根香港（香港首间跨国人寿保险公司，2027 年入港 135 周年）"
                    ),
                    "status": "已核实修正（可对外）",
                    "source": source or "Corporate Brochure 2026.09 p5-6",
                    "note": (
                        "已纠正旧手册印刷笔误（严禁再写「1892 年始于加拿大」或「1865 年创立于多伦多」）；"
                        "1865 年创立地为加拿大蒙特利尔，多伦多为后来设立的全球总部城市；"
                        "须严格区分集团创立（1865 蒙特利尔 / 逾 160 年）与香港扎根（1892 香港 / 逾 130 年）。"
                    ),
                }
            )
            continue

        # #7 KiRLPg -> split safe gov MPF fact vs banned "增长第一"
        if rec_id == "KiRLPg" or ("强积金供应商" in fact and "第一" in fact):
            split_ids.append(rec_id or "KiRLPg")
            verified_rows.append(
                {
                    "id": f"{rec_id or 'KiRLPg'}-A",
                    "fact": "连续两度获选香港特区政府强积金供应商",
                    "status": "客户确认（可对外）",
                    "source": source or "Corporate Brochure 2026.09 p5-6",
                    "note": "拆自原记录 KiRLPg 安全前半句，可正常对外引用。",
                }
            )
            restricted_rows.append(
                {
                    "id": f"{rec_id or 'KiRLPg'}-B",
                    "raw_claim": "过去 10 年强积金资产净值累积增长第一",
                    "redline": "**禁止直出小红书**（触发广告法绝对化禁词「第一」）",
                    "safe_rewrite": "改写为“过去 10 年强积金资产净值累积增长位居市场前列”（若需保留原措辞，须走专项法务/合规审批）",
                    "source": source or "Corporate Brochure 2026.09 p5-6",
                }
            )
            continue

        # #2 9JKjcu -> add 2027-02-22 guardrail
        if rec_id == "9JKjcu":
            note = (
                "2027-02-22 为入港 135 周年；在该日期前严禁写成「逾 135 年」，"
                "统一写「逾 130 年」或「近 135 年 / 2027 年迈向入港 135 周年」。"
            )
        # #5 hYBPbw -> explicitly scope S&P AA entity to 香港永明金融有限公司 + AA- guardrail
        elif rec_id == "hYBPbw":
            fact = (
                "香港永明金融有限公司（Sun Life Hong Kong Limited）获标普全球评级 AA"
                "（2026-03 由 AA- 上调，展望稳定，核心子公司）"
            )
            note = (
                "引用标普 AA 评级时必须明确主体为「香港永明金融有限公司（Sun Life Hong Kong Limited）」；"
                "禁止继续单独使用过期的「AA-」（仅可在说明「2026-03 由 AA- 上调至 AA」时提及）；"
                "资产管理规模须附币种见下方 2026 基准数据。"
            )
        # #6 TcmxQ5 -> add AUM qualifier
        elif rec_id == "TcmxQ5":
            note = "建议保留口径限定「按资产管理规模（AUM）计」。"
        # #8 PPFXHm -> pair with Making life brighter
        elif rec_id == "PPFXHm":
            note = "已对外发布；对外常与中文品牌主线「点亮美好人生」/ Tagline `Making life brighter` 协同使用。"

        verified_rows.append(
            {
                "id": rec_id or "-",
                "fact": fact,
                "status": f"{source_status or '已核实'}（可对外：{usable or '是'}）",
                "source": source or "-",
                "note": note or "无",
            }
        )

    audit_flags["fact_sheet_fixed_records"] = fixed_ids
    audit_flags["fact_sheet_split_records"] = split_ids
    audit_flags["fact_sheet_dropped_records"] = dropped_ids
    audit_flags["fact_sheet_expired_redline_records"] = expired_ids
    audit_flags["corrupted_wecom_json_cleaned"] = corrupted_cleaned

    lines: list[str] = [
        "# Sun Life 永明已核实品牌事实库（Verified Brand Facts）",
        "",
        "> **使用原则**：所有涉及永明历史、评级、资管规模、市场地位及第三方调研的数字，均须以本文件或当轮客户书面确认原件为准；未在本文件或输入素材中出现的具体数字、排名或年份，必须显式标注 `[待核]`，严禁凭记忆编造。",
        "",
        "## 一、已核实可对外使用的品牌核心事实",
        "",
        "| ID | 准确事实口径 | 状态 | 来源 | 使用边界与防错提示 |",
        "|---|---|---|---|---|",
    ]
    for row in verified_rows:
        lines.append(
            f"| `{row['id']}` | {row['fact']} | {row['status']} | {row['source']} | {row['note']} |"
        )

    lines.extend(
        [
            "",
            "## 二、合规限用事实（禁止直出小红书，须改写）",
            "",
            "| ID | 原始记录要点 | 合规限制 | 小红书安全改写口径 | 来源 |",
            "|---|---|---|---|---|",
        ]
    )
    for row in restricted_rows:
        lines.append(
            f"| `{row['id']}` | {row['raw_claim']} | {row['redline']} | {row['safe_rewrite']} | {row['source']} |"
        )

    lines.extend(
        [
            "",
            "## 三、已过期权益永久红线（Hard Block）",
            "",
        ]
    )
    if expired_redlines:
        for item in expired_redlines:
            lines.append(f"- **[{item['id']}] {item['rule']}**")
            lines.append(f"  - 执行细则：{item['detail']}")
            lines.append(f"  - 依据来源：{item['source']}")
    else:
        lines.append(
            f"- **谷爱凌活动权益已于 {EILEEN_GU_EXPIRY_DATE} 过期，严禁新稿使用其素材或暗示代言**。"
        )

    lines.extend(
        [
            "",
            "## 四、已核实 2026 集团基准与第三方权威研究数据（含严格分母口径）",
            "",
            "> **硬规则**：引用下方任一数据时，必须保留对应**出处、地域边界与子组分母**；严禁将亚洲六地调研（不含中国内地）写成「中国父母 / 中国家庭」，严禁偷换子组分母。",
            "",
            "| 数据维度 | 准确数字与可对外口径 | 严格分母 / 地域 / 合规限定 | 权威来源 |",
            "|---|---|---|---|",
            "| **集团资管规模（AUM）** | 约 **1.60 万亿加元**（约 **8.83 万亿港元**） | 必须注明币种，不可混用或漏写货币单位 | Sun Life 2025 Annual Report / Corporate Brochure |",
            "| **标普全球评级（主体明确）** | **香港永明金融有限公司（Sun Life Hong Kong Limited）**获标普全球评级 **AA**（2026-03 由 AA- 上调，展望稳定，核心子公司） | 凡引用标普 AA 评级**必须明确主体为香港永明金融有限公司**；禁止单独沿用过期评级 `AA-`（仅可在说明「由 AA- 上调至 AA」时提及） | Corporate Brochure 2026.09 p14 |",
            "| **内地创富一代年龄 & 香港跨境规模** | 中国内地创富一代中位数年龄约 **56 岁**；香港跨境财富管理规模约 **2.9 万亿美元**（**位居全球前列**），内地资金占比近六成 | 小红书及内地对外文案**严禁写「全球最大」**，必须改写为「位居全球前列」 | BCG《2026 全球财富报告》 |",
            "| **二代年龄、共同领航与留学比例** | 二代平均年龄约 **39 岁**；约 **97%** 经历两代共同管理（Co-Piloting）；至少 **56%** 具海外留学背景 | 样本为胡润承创研究 150 位上榜者，不可泛化为全部中国家庭 | 胡润 2026 承创研究（n=150） |",
            "| **永明亚洲传承担忧（52%）** | 在「担心财富难以跨代延续」的子组中，**52%** 担心继承人尚未准备好管理财富 | **覆盖亚洲六地（n=3,073），不含中国内地**；必须保留「有延续担忧子组」分母，严禁写成「52% 的中国父母」 | Sun Life 永明亚洲 2026《亚洲财富传承研究》 |",
            "| **永明亚洲启动规划年龄与未规划比例（44 岁 / 59%）** | 受访者平均 **44 岁**开始思考传承；在「尚未启动传承规划」子组中，**59%** 未考虑如何着手规划 | **覆盖亚洲六地，不含中国内地**；59% 仅针对「未启动规划」子组，不可偷换为全样本 | Sun Life 永明亚洲 2025《Passing the Torch》 |",
            "| **永明亚洲退休后支持亲属（77%）** | **77%** 受访者预计退休后仍将继续在财务或生活上支持子女或其他亲属 | **覆盖亚洲六地（n=3,006），不含中国内地**；不可写成「77% 的中国父母」 | Sun Life 永明亚洲《Retirement Reimagined 2026》（P4） |",
            "| **内地高净值未来 3–5 年核心财富目标** | **47%** 看重「财务安全」、**44%** 看重「保护财富」 | 样本 **n=600**，题目为多选，须标注调研来源与多选口径 | CMI 永明内地高净值调研（n=600） |",
            "| **内地高净值传承风险认知** | **42%** 将「继承人准备不足或缺乏管理财富能力」列入前三大传承风险 | 样本 **n=102**（可投资资产 ≥ 200 万美元，A7 题多选三项） | 汇丰保险《中国内地高资产净值财富传承规划报告》 |",
            "",
        ]
    )

    return "\n".join(lines)


def build_compliance_redlines(source_dir: Path, audit_flags: dict[str, Any]) -> str:
    """Build `02_compliance_redlines.md` merging redlines, checklist, Eileen Gu expiry & design.md rules."""
    compliance_raw = _read_optional_text(source_dir / REL_COMPLIANCE_MD) or ""
    checklist_path = source_dir / REL_CHECKLIST_JSON
    design_raw = _read_optional_text(source_dir / REL_DESIGN_MD) or ""

    checklist_by_cat: dict[str, list[str]] = {
        "保险合规": [],
        "品牌视觉": [],
        "平台发布": [],
    }
    seen_items: set[str] = set()
    if checklist_path.is_file():
        checklist_data = json.loads(checklist_path.read_text(encoding="utf-8"))
        for rec in checklist_data.get("records", []):
            vals = rec.get("values") or {}
            item_text, _ = clean_wecom_field(vals.get("检查项"))
            cat_text, _ = clean_wecom_field(vals.get("类别"))
            if not item_text:
                continue
            norm_key = re.sub(r"\s+", "", item_text)
            if norm_key in seen_items:
                continue
            seen_items.add(norm_key)
            checklist_by_cat.setdefault(cat_text or "其他", []).append(item_text)
    else:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_CHECKLIST_JSON))

    has_design = bool(design_raw.strip())
    if not has_design:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_DESIGN_MD))

    # Extract key per-line compliance rules from `合规红线与话术.md` while dropping outdated Eileen Gu quota & placeholders
    has_compliance_md = bool(compliance_raw.strip())
    if not has_compliance_md:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_COMPLIANCE_MD))

    lines: list[str] = [
        "# Sun Life 永明小红书与传播合规红线（Compliance & Brand Guardrails）",
        "",
        "> **适用范围**：Sun Life 永明中国内地小红书官号及港陆协同传播的所有选题、图文、快剪脚本、报告解读与达人内容。任何触碰下列「一票否决红线」的稿件均须拦截修订，不得送审或发布。",
        "",
        "## 一、通用内容与金融合规红线（全部内容适用）",
        "",
        "1. **严禁绝对化与收益承诺词**：全文不得出现「保证」「最」「第一」「稳赚」「零风险」「保本保息」「绝对安全」「顶级」「顶尖」「唯一」「全球最大」等绝对化或承诺性表述。",
        "   - *合法例外*：仅可在监管要求区分保单结构时使用「非保证」「保证与非保证」「保证利益」「保证现金价值」；序数词如「第一步 / 第一次 / 第一时间」与日常时间词如「最近 / 最后 / 最终 / 最初」不属广告法极限词。",
        "2. **分红与红利必标「非保证」**：凡提及分红、红利、派息、复归红利、终期红利或分红实现率，**必须明确标注「分红属非保证利益，过往表现不代表未来回报」**，严禁以过往派息率或实现率暗示未来回报。",
        "3. **不推具体产品与费率**：官号内容（含教育金、养老金、财富规划、科普）默认停留在规划思路与底层机制层，不做具体产品推介、不列计划费率表、不演示年化收益 / IRR、不引导「私信发方案」。若特定项目经客户书面批准提及产品信息，须与获批材料完全一致，不得扩大服务范围。",
        "4. **调研数据严守样本与分母边界**：所有数字须出自原报告或已核实事实库并标注出处；引用 Sun Life 永明亚洲研究（52% / 59% / 77% 等）时，**必须写明「覆盖亚洲六地，不含中国内地」及对应子组分母**，严禁写成「中国父母 / 中国家庭」，亦不替客户背书报告结论之外的推断。",
        "5. **理赔与健康案例全匿名、不承诺时效**：",
        "   - 案例必须完全匿名化，**严禁出现可识别身份的「年龄 + 城市/地区 + 职业/姓氏」组合**（如「38 岁深圳科技公司张先生」）。",
        "   - 严禁暗示理赔必然成功或承诺理赔时效（禁用「必然获赔 / 一定赔 / 秒赔 / 三天快速到账」）。",
        "   - 医疗资源对接、免找数、陪诊等表述须严格以客户当轮确认的服务清单为准，严禁虚构第一人称「我经手的赔案 / 我的客户」。",
        "6. **嘉宾、达人与素材授权清权**：达人/嘉宾内容与第三方实拍素材上线前须取得书面授权与合规商业标注；封面统一 3:4，无水印、无外链，严禁搬用未授权第三方原帖或照片。",
        "",
        "## 二、谷爱凌活动权益永久过期红线（Hard Block · Post-2026-11-27）",
        "",
        f"- **权益已全面到期**：谷爱凌相关活动素材传播硬截止日为 **{EILEEN_GU_EXPIRY_DATE}**（已过期）。",
        "- **双重禁令**：",
        "  1. **严禁**在新发布稿件、图文封面、短视频切片或二次剪辑中复用任何谷爱凌活动照片、视频或肖像；",
        "  2. **永久严禁**在任何语境下暗示谷爱凌为 Sun Life 永明品牌代言人、品牌大使或长期形象代表。",
        "",
        "## 三、品牌视觉、内地 China-HK Logo 与排版硬规则（Brand Central 2026-12-01）",
        "",
        "1. **中国大陆新旧 Logo 分流（严禁混拼、严禁孤立 Sun Dot）**：",
        "   - **中国大陆传播**（含内地向小红书、内地物料、面向内地受众的中文资产）在客户书面确认换标前，**继续统一使用旧版 China-HK 完整 Logo 原件**，放于画面角落克制呈现，不得拉伸、裁切、改色或侵占净空。",
        "   - **严禁**在内地物料中混用新版 `Sunlife` 标，**严禁**在旧标中拆出 Sun Globe 作装饰，亦**严禁**在版面角落放置形似新 Logo `Sun Dot` 的孤立纯黄色圆点图形。",
        "2. **色彩与对比度硬约束**：",
        "   - 主导明亮杂志刊物风：`White` (`#FFFFFF`, ~50%) + `Sunlife Warm Yellow` (`#FFF8E0`, ~40%) + `Sunlife Blue` (`#003946`, ~5%，主标题与品牌深青)。",
        "   - `Sunlife Yellow` (`#FEBE10`) 仅限极克制细线或微弱点缀，**禁止作为页面背景或满屏大黄块**；黄色文字严禁压浅底。",
        "   - `Sunlife Deep Yellow` (`#ECC474`) 仅限 3D 抽象插画背景，强调色仅限图表与数据层级区分。",
        "3. **字体与图上压字规范**：",
        "   - 退役字体禁令：**`Agenda` 与 `Giovanni` 已正式退役，严禁在任何新物料中使用**。",
        "   - 中文标准字体：**`Noto Serif SC / TC`**（主标题，Regular & Medium）+ **`Noto Sans SC / TC`**（次级标题与正文，Regular & Medium）；英文标准字体：`Sunlife New Display`（Bold 仅限 ≤30pt，严禁斜体与全大写）+ `Sunlife New Text`。",
        "   - 摄影图上压字：**严禁叠加半透明黑/彩遮罩、背景模糊、文字投影（drop shadow）或文字描边（outline）**；文字须避开人脸与主体动作。",
        "   - 插画战术边界：插画仅限上线周期 `<= 1 周` 的非周期性物料，须呈现侧光清晰硬边阴影，且**严禁出现清晰可辨的人脸**。",
        "",
        "## 四、双语名称与写作机械规范（Brand Central 2026-12-01）",
        "",
        "- **品牌名称与 Tagline**：",
        "  - 英文品牌一律写作 **`Sunlife`**（合并为一词、仅 `S` 大写、不可拆行；除正式财务披露外停用 `Sun Life Financial` / `Sunlife Financial`）。",
        "  - 中文内地传播按现行确认口径写 **`Sun Life永明`** / `永明` / `香港永明`。",
        "  - Tagline 固定写 **`Making life brighter`**（句首大写、其余小写、**末尾绝不加句号/感叹号/问号**，不可改为 `We're making life brighter`）。",
        "- **大小写与英文体例**：",
        "  - **`Client` / `Clients` 永远首字母大写**；`advisors`、`brokers`、`consultants`、`plan sponsors` 一律小写。",
        "  - 亚洲英文遵循 AP Stylebook + *Webster's*：主动语态、句首大写标题（Sentence case）、0–9 拼写 / 10+ 阿拉伯数字、破折号用前后带空格 en dash（` – `）、不用牛津逗号（除防歧义）。",
        "- **严肃主题零 Emoji**：保单条款、理赔、身故、癌症/重疾/危疾、投资披露与致歉类文案**严禁使用任何 Emoji**。",
        "- **致歉沟通硬规则**：首段直接担责道歉（用 `I'm sorry for...` / `We extend our apologies`；禁用 `Please accept my/our apology`、禁用 `sorry you feel...` 或甩锅「系统原因/系统延迟」），**致歉内容中严禁夹带任何产品推荐、优惠或品牌营销信息**。",
        "- **身故、理赔与包容用词**：",
        "  - 一律称 **`life claims`**（严禁 `death claims`）；涉及已故 Client 用 `passing`，慰问用 `We offer our heartfelt condolences`（禁用 `please accept our condolences`）；涉及自杀用 **`died by suicide`**（严禁 `commit suicide`）。",
        "  - 规避非包容或带冒犯隐喻的英文词：禁用 `guys` / `girls`、`tribe`、`grandfathered`、`blacklisted`、`land and expand`；未知性别用姓名或单数 `they/their`。",
        "",
        "## 五、发布前核对清单（合并去重自发布检查清单）",
        "",
    ]

    category_order = ["保险合规", "品牌视觉", "平台发布"]
    for cat in category_order:
        items = checklist_by_cat.get(cat, [])
        if not items:
            continue
        lines.append(f"### {cat}")
        for item in items:
            lines.append(f"- [ ] {item}")
        lines.append("")

    # Any extra categories if present
    for cat, items in checklist_by_cat.items():
        if cat not in category_order and items:
            lines.append(f"### {cat}")
            for item in items:
                lines.append(f"- [ ] {item}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _sanitize_brand_voice_skill(raw: str) -> str:
    text = strip_yaml_frontmatter(raw)
    replacements = [
        ("`01_Client_Materials/Brand Guide_New/`（2026-12-01 Brand Central）", "2026-12-01 Brand Central 官方品牌规范"),
        ("[design.md](../../../design.md)", "品牌视觉与设计准则（见 `02_compliance_redlines.md`）"),
        ("（`08_RedNote/09_tracking/合规红线与话术.md`）", "（见 `02_compliance_redlines.md`）"),
        ("`01_Client_Materials/` 或", "客户当轮确认材料、已核实品牌事实库（`01_brand_facts_verified.md`）或"),
        ("[精选对照示例与来源](references/examples.md)", "下文《精选对照示例》"),
    ]
    for old, new in replacements:
        text = text.replace(old, new)
    # Remove any leftover workspace-relative or absolute user paths
    text = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", text)
    return text.strip()


def _sanitize_brand_voice_examples(raw: str) -> str:
    # Strip the entire `## 核心依据与回查入口` reference table (contains /Users/mikawang/... & internal folders)
    text = re.split(r"\n+---\s*\n+##\s*核心依据与回查入口|\n+##\s*核心依据与回查入口", raw, maxsplit=1)[0]
    text = text.replace("# Sun Life Brand Voice 精选对照示例与来源", "## 精选对照示例（公关套话 vs 旧科普腔 vs 新 Sun Life 语感）")
    # Add inline mainland XHS caution note on `顶尖医院` in Example #3
    if "顶尖医院" in text and "优质/知名医院" not in text:
        text = text.replace(
            "把香港顶尖医院与大湾区及内地合作医疗网络接在一起",
            "把香港顶尖医院（⚠️ 内地小红书对外文案须改写为「优质/知名医院」，避免触发广告法绝对化禁词）与大湾区及内地合作医疗网络接在一起",
        )
    text = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", text)
    return text.strip()


def build_brand_voice(source_dir: Path, audit_flags: dict[str, Any]) -> str:
    """Build `03_brand_voice.md` from `sunlife-brand-voice` skill + examples with graceful fallback."""
    skill_raw = _read_optional_text(source_dir / REL_VOICE_SKILL)
    examples_raw = _read_optional_text(source_dir / REL_VOICE_EXAMPLES)

    parts: list[str] = []
    if skill_raw:
        parts.append(_sanitize_brand_voice_skill(skill_raw))
    else:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_VOICE_SKILL))
        design_raw = _read_optional_text(source_dir / REL_DESIGN_MD) or ""
        writing_sec = _extract_markdown_section(design_raw, "## 7.") or ""
        parts.append(
            "\n".join(
                [
                    "# Sun Life 品牌语言与表达准则（Brand Voice · 降级基线）",
                    "",
                    "> **品牌人格**：**清透的百年内行（Clear-Eyed Long-Term Partner）**——站在高净值及富裕家庭同一侧，明朗、理性乐观、克制平视。",
                    "",
                    "## 四项核心表达判断",
                    "1. **气场与温度（Bright Clarity）**：明朗的理性乐观；不写友邦式家庭催泪、不写富卫式热闹网感、不写大众中产焦虑恐吓。",
                    "2. **去永明化检验（Claim + Hard Proof）**：删掉「永明 / Sunlife」后如果放任何一家保司都成立，就是空话，必须重写成「一句立得住的判断 + 可核实的硬事实/机制」。",
                    "3. **内行检验（Plain Language ≠ 外行浅写）**：先懂底层机制，再讲影响家庭做决定的那一层后果，保留关键数据与取舍逻辑。",
                    "4. **金融精度与合规护栏**：分红必标非保证、调研严守分母与地域边界、不虚构第一人称理赔经历、致歉零营销。",
                    "",
                    writing_sec,
                ]
            ).strip()
        )

    if examples_raw:
        parts.extend(["", "---", "", _sanitize_brand_voice_examples(examples_raw)])
    else:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_VOICE_EXAMPLES))

    return "\n".join(parts).rstrip() + "\n"


def normalize_brand_facts_in_markdown(text: str) -> str:
    """Auto-correct known founding-city (Toronto -> Montreal) phrasing in ingested markdown.

    Preserves explicit anti-pattern examples (e.g. `❌ 误写成“...1865 年创立于多伦多”`).
    """
    warn_ctx_re = re.compile(r"(?:❌|误写成|严禁|禁止|勿写|错句)")

    def _replace_unless_warning(pattern: re.Pattern[str], repl: str, src: str) -> str:
        def _cb(match: re.Match[str]) -> str:
            line_start = src.rfind("\n", 0, match.start()) + 1
            cell_start = max(line_start, src.rfind("|", line_start, match.start()) + 1)
            prefix = src[cell_start : match.start()]
            if warn_ctx_re.search(prefix):
                return match.group(0)
            return repl

        return pattern.sub(_cb, src)

    cleaned = text
    rules: tuple[tuple[re.Pattern[str], str], ...] = (
        (
            re.compile(r"\*\*1865\s*年(?:创立于|始于)(?:加拿大)?多伦多\*\*（逾\s*160\s*年）"),
            "**1865 年创立于加拿大蒙特利尔**（逾 160 年，现全球总部位于多伦多）",
        ),
        (
            re.compile(r"1865\s*年(?:创立于|始于)(?:加拿大)?多伦多（逾\s*160\s*年）"),
            "1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）",
        ),
        (
            re.compile(r"1865\s*年(?:创立于|始于)(?:加拿大)?多伦多"),
            "1865 年创立于加拿大蒙特利尔（现全球总部位于多伦多）",
        ),
        (
            re.compile(r"1865\s*加拿大多伦多创立（逾\s*160\s*年）"),
            "1865 加拿大蒙特利尔创立（逾 160 年，现全球总部位于多伦多）",
        ),
        (
            re.compile(r"1865\s*加拿大多伦多创立"),
            "1865 加拿大蒙特利尔创立（现全球总部位于多伦多）",
        ),
    )
    for pat, repl in rules:
        cleaned = _replace_unless_warning(pat, repl, cleaned)
    return cleaned


def _sanitize_training_table_block(text: str) -> str:
    """Remove internal team names, KPI 195, meeting dates, and internal asset paths from workshop excerpts."""
    cleaned = normalize_brand_facts_in_markdown(text)
    # Remove internal image filename parentheticals like （`p36_family_19children.jpg`）
    cleaned = re.sub(r"（`[^`]+\.(?:jpg|jpeg|png|webp)`）", "", cleaned)
    # Remove external writer personal name
    cleaned = cleaned.replace("外部写手（Maggie）或资深文案", "外部专业写手或资深编辑")
    cleaned = cleaned.replace("（如 Maggie）", "")
    cleaned = cleaned.replace("Maggie", "外部专业写手")
    # Strip meeting date tags
    cleaned = re.sub(r"（12/16\s*评审同步）", "", cleaned)
    # Strip any local paths
    cleaned = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", cleaned)
    return cleaned.strip()


def build_editorial_positioning(source_dir: Path, audit_flags: dict[str, Any]) -> str:
    """Build `04_editorial_positioning_5columns.md` from PocketCard + sanitized competitor & 5-source SOPs."""
    pocket_raw = _read_optional_text(source_dir / REL_POCKET_CARD)
    if not pocket_raw:
        raise FileNotFoundError(f"Required PocketCard not found: {source_dir / REL_POCKET_CARD}")

    pocket_clean = normalize_brand_facts_in_markdown(strip_yaml_frontmatter(pocket_raw))
    training_raw = _read_optional_text(source_dir / REL_TRAINING_WORKSHOP)
    parts: list[str] = [
        "# Sun Life 永明小红书编辑定位、五大官方栏目与采编方法",
        "",
        pocket_clean
        .replace("# 永明内容编辑口袋速查卡（2 页随身版）", "## 一、编辑口袋速查基准（定位 · 支柱 · 五大官方栏目 · 四步口诀）")
        .strip(),
    ]

    if training_raw:
        competitor_sec = _extract_markdown_section(training_raw, "### 1.2")
        before_after_sec = _extract_markdown_section(training_raw, "### 2.3")
        five_sources_sec = _extract_markdown_section(training_raw, "### 3.1")
        interview_sec = _extract_markdown_section(training_raw, "### 3.2")
        visual_sec = _extract_markdown_section(training_raw, "### 3.3")

        parts.extend(["", "---", "", "## 二、竞品身位差异化与采编作业 SOP"])

        if competitor_sec:
            # Strip section numbering and duration suffix
            comp_clean = re.sub(r"^###\s*1\.2\s*", "### ", competitor_sec)
            comp_clean = re.sub(r"（\d+\s*min）", "", comp_clean)
            parts.extend(["", _sanitize_training_table_block(comp_clean)])

        if five_sources_sec:
            # Keep only up to the end of the markdown table (drop internal team workload/KPI callout below table)
            table_lines: list[str] = []
            for line in five_sources_sec.splitlines():
                if line.lstrip().startswith("> **给团队的减压实话"):
                    break
                table_lines.append(line)
            sop_clean = "\n".join(table_lines).strip()
            sop_clean = re.sub(r"^###\s*3\.1\s*", "### ", sop_clean)
            sop_clean = re.sub(r"（\d+\s*min）", "", sop_clean)
            parts.extend(["", _sanitize_training_table_block(sop_clean)])

        if before_after_sec:
            ba_clean = re.sub(r"^###\s*2\.3\s*", "### ", before_after_sec)
            ba_clean = re.sub(r"（\d+\s*min）", "", ba_clean)
            parts.extend(["", _sanitize_training_table_block(ba_clean)])

        if interview_sec:
            iv_clean = re.sub(r"^###\s*3\.2\s*", "### ", interview_sec)
            iv_clean = re.sub(r"（\d+\s*min）", "", iv_clean)
            parts.extend(["", _sanitize_training_table_block(iv_clean)])

        if visual_sec:
            vis_clean = re.sub(r"^###\s*3\.3\s*", "### ", visual_sec)
            vis_clean = re.sub(r"（\d+\s*min）", "", vis_clean)
            parts.extend(["", _sanitize_training_table_block(vis_clean)])
    else:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_TRAINING_WORKSHOP))
        parts.extend(
            [
                "",
                "---",
                "",
                "## 二、竞品身位差异化对照表",
                "",
                "| 品牌 | 公众常见印象 | 永明（Sun Life）差异化底色 | 写稿避坑提醒 |",
                "|---|---|---|---|",
                "| **友邦（AIA）** | 大体量、大众温情 | 1865 加拿大蒙特利尔创立（逾 160 年，现全球总部位于多伦多）· 1892 扎根香港 | 避开友邦式家庭催泪大团圆 |",
                "| **保诚（Prudential）** | 港险强心智、主打分红储蓄 | 香港永明金融有限公司标普全球评级 AA（2026-03 由 AA- 上调，展望稳定，核心子公司）· 全球资管底盘（1.60 万亿加元） | 别用收益演示数字硬卷 |",
                "| **富卫（FWD）** | 年轻化、港味娱乐社交感 | 清透的百年内行（克制、平视、不喧哗） | 禁用网络烂梗与过度港味网红符号 |",
                "| **宏利（Manulife）** | 加拿大背景、康健/强积金声量强 | 全港每 7 人有 1 位永明客户 · 全港第三大强积金服务商 · 跨境传承生态 | 钉在具体履历与传承视角，勿泛喊口号 |",
            ]
        )

    return "\n".join(parts).rstrip() + "\n"


def build_anonymized_qc_principles() -> str:
    """Return the 7 anonymized structural QC principles safe for external writers."""
    return "\n".join(
        [
            "## 实务审稿校准七原则（脱敏提炼版）",
            "",
            "1. **标准交稿结构与多稿分工**：小红书图文送审通常包含 3 个备选标题、简洁正文、出处与注释、话题标签及逐张配图的上图文案；同一活动的多篇预热须各有侧重，避免重复背景。",
            "2. **官号视角与嘉宾身份边界**：品牌自办活动的首发直击须由官号讲清何时何地、品牌主办角色与核心发布信息；首句可用嘉宾观点吸引读者，但不可把嘉宾出席写成主要新闻，不可混淆主持人与对谈嘉宾，更不可暗示代言。",
            "3. **活动直击 vs 快剪配文分工**：图文直击保留完整事件与议题信息；视频快剪配文保持简短，仅交代理解视频所需的背景并尽快落到一个片中可兑现的看点；快剪脚本须标明可拍画面/景别、花字、候选同期声（标明可随现场素材调整）与配乐方向。",
            "4. **达人「换人检验」与真实场景核对**：多份达人稿须通过换人检验（视角、个人经历与论证不可彼此互换）；脚本描述的现场环节须与实际活动布置一致（勿编造现场不存在的展区）；严格按当轮泛科普/产品边界控制具体产品名与权益表述，保持前后情绪连贯。",
            "5. **品牌论述去绝对化与稳健表达**：撰写品牌积淀时，优先使用「跨越百年的稳健与长期承诺」「时间积淀、稳健实力、客户信任、长期陪伴」等稳健表达，替代易引发过度承诺联想的「百年名企的确定性」。",
            "6. **严格区分集团历史与香港年限**：保留历史表述时，须分别写清集团创立（1865 年加拿大蒙特利尔，逾 160 年，现全球总部位于多伦多）与扎根香港（1892 年香港，逾 130 年 / 2027 年 135 周年），并逐处核对「逾 / 近 / 约」限定词与出处；引用标普 AA 评级须明确主体为香港永明金融有限公司（Sun Life Hong Kong Limited）。",
            "7. **报告解读先立真问题并防范数据采集误解**：报告官宣与数据解读在亮出框架前，须先交代原有单一视角的局限（说明问题为何成立）；区分发布方、研究方与品牌案例，正文与图卡同步保留角标和来源，并审慎处理样本量露出，避免引发品牌自行收集用户数据的误解。",
        ]
    )


def strip_internal_qc_section(qc_markdown: str) -> str:
    """Replace the fenced internal QC calibration block with the anonymized 7-principle distillation."""
    anonymized = build_anonymized_qc_principles()
    if INTERNAL_QC_START_MARKER in qc_markdown and INTERNAL_QC_END_MARKER in qc_markdown:
        pattern = re.compile(
            re.escape(INTERNAL_QC_START_MARKER) + r".*?" + re.escape(INTERNAL_QC_END_MARKER),
            flags=re.DOTALL,
        )
        return pattern.sub(anonymized, qc_markdown).rstrip() + "\n"

    # Fallback if called on markdown without comment markers
    if INTERNAL_QC_HEADING in qc_markdown:
        prefix = qc_markdown.split(INTERNAL_QC_HEADING, 1)[0].rstrip()
        return f"{prefix}\n\n{anonymized}\n"

    return qc_markdown.rstrip() + "\n\n---\n\n" + anonymized + "\n"


def _sanitize_qc_skill(raw: str) -> str:
    text = strip_yaml_frontmatter(raw)
    # Replace workspace path-heavy bullet with clean KB-native lookup guidance
    text = re.sub(
        r"^- 在 Sun Life 工作区优先从当前工作流 README 与.*?参见 \[案例与来源\]\(references/review-evidence\.md\)。\s*$",
        (
            "- 核对品牌事实、合规红线、语感准则与栏目口径时，优先对照本知识库内的 "
            "`01_brand_facts_verified.md`、`02_compliance_redlines.md`、`03_brand_voice.md` 与 "
            "`04_editorial_positioning_5columns.md`（中国大陆向小红书在客户书面确认换标前继续沿用旧版 China-HK Logo）。"
            "需要校准活动稿与报告稿时，对照同件型样稿与下方审稿校准原则。"
        ),
        text,
        flags=re.MULTILINE,
    )
    text = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", text)
    return text.strip()


def build_qc_rubric(
    source_dir: Path,
    audit_flags: dict[str, Any],
    *,
    include_internal_evidence: bool = True,
) -> str:
    """Build `05_qc_rubric.md` from `sunlife-social-content-qc` SKILL + fenced internal calibration."""
    qc_skill_raw = _read_optional_text(source_dir / REL_QC_SKILL)
    evidence_raw = _read_optional_text(source_dir / REL_QC_EVIDENCE)

    if qc_skill_raw:
        base_text = _sanitize_qc_skill(qc_skill_raw)
    else:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_QC_SKILL))
        base_text = "\n".join(
            [
                "# Sun Life 小红书内容 QC（降级基线）",
                "",
                "按香港永明项目标准做送审前品牌与合规预审。可送审为内部 QC 结论，正式品牌、合规和权利审批由相应负责人确认。",
                "",
                "## 审核共同问题",
                "1. **事实和表述范围**：核对主体、时间、数据限定、出处与注释，逐处核对「逾 / 近 / 约」。",
                "2. **信息与形式**：核对标题备选、正文、注释来源、话题标签及逐张图卡上屏文案。",
                "3. **素材、归属和版本**：严防把计划写成已发生、把提纲写成现场原话、把嘉宾参与写成代言或把合作方研究写成品牌自采。",
                "",
                "## 结论分级",
                "- **可送审（GREEN）**：本次范围内无必须修正事项，无影响结论的证据缺口。",
                "- **修改后送审（RED / YELLOW）**：写明位置、可观察问题、依据与可直接替换写法。",
                "- **待确认（YELLOW）**：写明缺哪份材料、应由哪方确认及须在哪一步前闭环。",
            ]
        )

    if include_internal_evidence and evidence_raw:
        ev_body = strip_yaml_frontmatter(evidence_raw).strip()
        ev_body = re.sub(r"^#\s*案例与来源\s*", "", ev_body).strip()
        ev_body = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", ev_body)
        return "\n".join(
            [
                base_text,
                "",
                "---",
                "",
                INTERNAL_QC_START_MARKER,
                INTERNAL_QC_HEADING,
                "",
                "> **内部使用边界**：本节保留历史审稿实证，仅供内部团队校准品牌方审稿标准与退改逻辑；"
                "**严禁在任何对外成稿、图卡、脚本或外发给外部写手的 brief 中引用下述具体客户姓名、团队姓名、KOL 名称、邮件日期或项目路径**。",
                "",
                ev_body,
                INTERNAL_QC_END_MARKER,
                "",
            ]
        )

    if include_internal_evidence and not evidence_raw:
        audit_flags.setdefault("skill_fallbacks_used", []).append(str(REL_QC_EVIDENCE))

    return f"{base_text}\n\n---\n\n{build_anonymized_qc_principles()}\n"


def _extract_xinyou_demo(source_dir: Path, as_of_date: date) -> str:
    """Extract and condense the `新事有明讯` demo so all 5 official columns have >=1 full demo."""
    v2_raw = _read_optional_text(source_dir / REL_PROTOTYPES_V2)
    if v2_raw:
        sec = _extract_markdown_section(v2_raw, "## 文章二｜`新事有明讯`")
        if sec:
            sec = sec.replace(
                "## 文章二｜`新事有明讯`（形态 B：独立读物田野手记，重构教育展报道）",
                "## Demo 06｜`新事有明讯`（独立读物田野手记 · 活动真问题提炼）",
            )
            # Clean internal generation hints and legacy phrasing
            sec = re.sub(
                r"（`proto2_field_journal/p2_01` – `p2_06`[^）]*）",
                "（共 6 页 · 3:4 编号纪实矩阵）",
                sec,
            )
            sec = sec.replace("（供 `image_gen` 创作锁定）", "（逐页上屏短文案）")
            sec = sec.replace("Sun Life 永明", "Sun Life永明")
            sec = sec.replace("收益保证", "未来收益承诺")
            if as_of_date < ANNIVERSARY_135_DATE:
                sec = sec.replace(
                    "中央标尺：`135年长期陪伴`",
                    "中央标尺：`逾 130 年长期陪伴（1892 扎根香港，迈向 2027 入港 135 周年）`",
                )
            sec = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", sec)
            return sec.strip()

    # Fallback condensed demo if v2 prototype file is absent in synthetic fixture
    return "\n".join(
        [
            "## Demo 06｜`新事有明讯`（活动真问题提炼示范）",
            "",
            "### 备选标题（≤20 字）",
            "1. **【推荐】** `香港教育展散场后，父母笔记里高频出现的 3 个词`",
            "2. `不发展会通稿：逛完香港教育展，家长关心的 3 件事`",
            "3. `把孩子升学表排到 2036 年后，父母最常问的 3 个问题`",
            "",
            "### 核心写作结构（去公关大合影通稿味）",
            "- **开篇**：不写“活动圆满成功”，直接切入现场父母反复追问的 3 个现实词：**路径弹性 / 时间错配 / 长期承接**。",
            "- **尾段与合规脚注**：`1892 年扎根香港逾 130 年，Sun Life永明陪过不止一代家庭走向更远的地方。本文为教育与家庭长期规划现场观察整理，不构成具体金融产品推荐或未来收益承诺。`",
            "- **话题标签**：`#新事有明讯` `#SunLife永明` `#国际教育规划` `#香港升学` `#长期主义`",
        ]
    )


def build_column_demos_sanitized(
    source_dir: Path,
    audit_flags: dict[str, Any],
    *,
    as_of_date: date,
) -> str:
    """Build `06_column_demos_sanitized.md` covering all 5 official columns."""
    demos_path = source_dir / REL_DEMOS_5
    if not demos_path.is_file():
        raise FileNotFoundError(f"Required demo notes file not found: {demos_path}")

    text = demos_path.read_text(encoding="utf-8")

    # 1. Strip internal review markers
    text = text.replace(
        "# 小红书「家庭财富刊物」· 5 篇季度 Demo 内部审阅稿",
        "# 小红书「家庭财富刊物」· 五大官方栏目示范笔记库（Sanitized Demos）",
    )
    text = text.replace(
        "5 篇分期示范笔记的**内部审阅稿，待授权、数据复核与合规审阅**。",
        "示范参考笔记（覆盖全部 5 大官方栏目；正式上线前须完成当轮授权、数据复核与合规审阅）。",
    )
    text = text.replace("内部审阅稿", "示范参考稿")

    # 2. Strip internal deck links like [主案 P38](../build/deck_shell.html#p36-family-demos)
    text = re.sub(
        r"（对应\[[^\]]+\]\(\.\./build/deck_shell\.html#[^)]+\)\s*和\s*\[[^\]]+\]\(\.\./build/deck_shell\.html#[^)]+\)）",
        "",
        text,
    )
    text = re.sub(r"\[([^\]]+)\]\(\.\./build/deck_shell\.html#[^)]+\)", r"\1", text)
    text = re.sub(r"\.\./build/deck_shell\.html#[A-Za-z0-9_-]+", "", text)

    # 3. Strip internal workspace relative file paths
    text = text.replace("`08_RedNote/09_tracking/合规红线与话术.md`", "`02_compliance_redlines.md`")
    text = text.replace("`research/04_xhs_family_keepsakes_20261213.html` ", "春节家庭旧物语境")
    text = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", text)

    # 4. Auto-fix `逾 135 年` -> `逾 130 年` before 2027-02-22
    fix_count = 0
    if as_of_date < ANNIVERSARY_135_DATE:
        text, fix_count = re.subn(r"逾\s*135\s*年", "逾 130 年", text)
    audit_flags["demo_135_to_130_fixes"] = fix_count

    # 5. Append Day-30 manually curated golden posts (zero-op when YAML absent/empty)
    golden_section = _extract_golden_posts_section(source_dir, as_of_date, audit_flags)

    # 6. Append condensed `新事有明讯` demo (Demo 06) right before the closing checklist
    xinyou_demo = _extract_xinyou_demo(source_dir, as_of_date)
    extra_demos = xinyou_demo
    if golden_section:
        extra_demos = extra_demos.rstrip() + "\n\n---\n\n" + golden_section
    checklist_marker = "## 全篇 5 篇上线前品牌与合规自检清单"
    if checklist_marker in text:
        head, tail = text.split(checklist_marker, 1)
        tail = tail.replace("（内部自检，非发布批准）", "（示范稿自检参考，非发布批准）")
        combined = (
            head.rstrip()
            + "\n\n---\n\n"
            + extra_demos
            + "\n\n---\n\n## 全栏目示范稿上线前品牌与合规自检参考"
            + tail
        )
    else:
        combined = text.rstrip() + "\n\n---\n\n" + extra_demos + "\n"

    # Update table overview mention so readers know Demo 06 covers 新事有明讯
    combined = combined.replace(
        "| **Demo 05** | `思考有明见` | 洞察 03（公域沉默转私域） | `给妈妈一张机票，她会去哪儿？` | 《两代人的答案》双人盲答 | 先猜家人的选择，再听本人回答 |",
        (
            "| **Demo 05** | `思考有明见` | 洞察 03（公域沉默转私域） | `给妈妈一张机票，她会去哪儿？` | 《两代人的答案》双人盲答 | 先猜家人的选择，再听本人回答 |\n"
            "| **Demo 06** | `新事有明讯` | 活动真问题提炼 | `香港教育展散场后，父母笔记里高频出现的 3 个词` | 香港高等教育及人才博览会田野观察 | 告别公关大合影通稿，把活动转译成家庭决策真问题 |"
        ),
    )

    return combined.rstrip() + "\n"


def _extract_golden_posts_section(
    source_dir: Path,
    as_of_date: date,
    audit_flags: dict[str, Any],
) -> str:
    """Optionally append Day-30 manually curated 2027 golden posts from `golden_posts_2027.yaml`.

    Strictly a no-op when the file is missing or its `posts` list is empty.
    """
    yaml_path = source_dir / REL_GOLDEN_POSTS_YAML
    if not yaml_path.is_file():
        audit_flags["golden_posts_loaded"] = 0
        return ""
    try:
        import yaml  # type: ignore[import-untyped]

        raw_cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    except Exception:
        audit_flags["golden_posts_loaded"] = 0
        return ""
    entries = raw_cfg.get("posts") if isinstance(raw_cfg, dict) else []
    if not isinstance(entries, list) or not entries:
        audit_flags["golden_posts_loaded"] = 0
        return ""

    posts_path = source_dir / REL_POSTS_JSON
    if not posts_path.is_file():
        audit_flags["golden_posts_loaded"] = 0
        return ""
    raw_ledger = json.loads(posts_path.read_text(encoding="utf-8"))
    raw_posts = raw_ledger.get("posts") or {}
    post_map: dict[str, dict[str, Any]] = {}
    if isinstance(raw_posts, dict):
        for k, v in raw_posts.items():
            if isinstance(v, dict):
                post_map[str(k)] = v
                if v.get("id"):
                    post_map[str(v["id"])] = v
    elif isinstance(raw_posts, list):
        for v in raw_posts:
            if isinstance(v, dict) and v.get("id"):
                post_map[str(v["id"])] = v

    tracking_root = (source_dir / "08_RedNote/09_tracking").resolve()
    valid_entries = [
        e for e in entries if isinstance(e, dict) and str(e.get("post_id") or "").strip()
    ]
    # Newest approved_date first, cap at 3 per column
    valid_entries.sort(key=lambda e: str(e.get("approved_date") or ""), reverse=True)
    per_col_count: dict[str, int] = {}
    blocks: list[str] = []

    for e in valid_entries:
        pid = str(e.get("post_id") or "").strip()
        column = str(e.get("column") or "未分类").strip()
        why_golden = str(e.get("why_golden") or "").strip()
        approved_date = str(e.get("approved_date") or "").strip()
        if per_col_count.get(column, 0) >= 3:
            continue
        post = post_map.get(pid)
        if not post:
            continue
        local_dir = str(post.get("local_dir") or "").strip()
        if not local_dir:
            continue
        post_md_path = (tracking_root / local_dir / "post.md").resolve()
        try:
            post_md_path.relative_to(tracking_root)
        except ValueError:
            continue
        if not post_md_path.is_file():
            continue

        body = strip_yaml_frontmatter(post_md_path.read_text(encoding="utf-8", errors="replace"))
        # Keep only the clean ## 正文 section when present
        m_body = re.search(r"(?m)^##\s*正文\s*$", body)
        if m_body:
            rest = body[m_body.end() :]
            m_next = re.search(r"(?m)^##\s+", rest)
            if m_next:
                rest = rest[: m_next.start()]
            body = rest.strip()
        body = re.sub(r"#([^#\n]+)\[话题\]#", r"#\1", body)
        body = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", body)
        body = re.sub(r"https?://www\.xiaohongshu\.com/\S+", "", body).strip()
        if as_of_date < ANNIVERSARY_135_DATE:
            body = re.sub(r"逾\s*135\s*年", "逾 130 年", body)
        body = body[:1800].strip()
        if not body:
            continue

        per_col_count[column] = per_col_count.get(column, 0) + 1
        title = str(post.get("title") or pid).strip()
        blocks.append(
            "\n".join(
                [
                    f"### 标杆实发｜`{column}` · {title}",
                    f"- **入选时间**：{approved_date or '待标注'}",
                    f"- **标杆理由**：{why_golden or '人工审核通过的 2027 高质量实发'}",
                    "",
                    body,
                ]
            )
        )

    audit_flags["golden_posts_loaded"] = len(blocks)
    if not blocks:
        return ""
    return "## 2027 人工精选实发标杆（Golden Posts）\n\n" + "\n\n---\n\n".join(blocks)


def _make_lead_80c(desc: str) -> str:
    """Clean hashtag clutter and whitespace, returning a compact 80-char lead preview."""
    if not desc:
        return ""
    cleaned = re.sub(r"#[^#\n]+\[话题\]#", "", desc)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:80]


def detect_daily_boost_spikes(snapshots_path: Path | None) -> set[str]:
    """Detect post IDs with a single-day spike (Δlikes >= 250 and Δcollects/Δlikes < 0.08)."""
    if snapshots_path is None:
        return set()
    resolved = snapshots_path.expanduser()
    if not resolved.is_file():
        return set()
    rows: list[dict[str, Any]] = []
    for line in resolved.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("date") and isinstance(obj.get("posts"), dict):
            rows.append(obj)
    if len(rows) < 2:
        return set()
    rows.sort(key=lambda r: str(r.get("date") or ""))
    spike_ids: set[str] = set()
    for prev_row, cur_row in zip(rows, rows[1:]):
        prev_posts = prev_row.get("posts") or {}
        cur_posts = cur_row.get("posts") or {}
        for pid, cur in cur_posts.items():
            prev = prev_posts.get(pid)
            if not isinstance(cur, dict) or not isinstance(prev, dict):
                continue
            d_likes = int(cur.get("likes") or 0) - int(prev.get("likes") or 0)
            d_collects = max(0, int(cur.get("collects") or 0) - int(prev.get("collects") or 0))
            if d_likes >= 250 and (d_collects / max(d_likes, 1)) < 0.08:
                spike_ids.add(str(pid))
    return spike_ids


def compute_traffic_signals(
    item: dict[str, Any],
    *,
    post_id: str,
    raw_date: str,
    spike_ids: set[str],
    as_of_date: date,
) -> tuple[float, float, str]:
    """Compute (collect_like_ratio, share_like_ratio, traffic_signal) for one post."""
    likes = int(item.get("likes") or 0)
    collects = int(item.get("collects") or 0)
    shares = int(item.get("shares") or 0)
    status = str(item.get("status") or "").strip()

    cl_ratio = round(collects / max(likes, 1), 3)
    sl_ratio = round(shares / max(likes, 1), 3)

    age_days: int | None = None
    if len(raw_date) >= 10:
        try:
            pub_date = date.fromisoformat(raw_date[:10])
            age_days = (as_of_date - pub_date).days
        except ValueError:
            age_days = None

    if age_days is not None and 0 <= age_days < 7 and status != "已定格":
        signal = "early_tracking"
    elif post_id in spike_ids or (likes >= 500 and cl_ratio < 0.08):
        signal = "suspected_boost"
    elif likes >= 30 and cl_ratio >= 0.40:
        signal = "organic_high_save"
    else:
        signal = "normal"

    return cl_ratio, sl_ratio, signal


def _analyze_published_posts(
    source_dir: Path,
    *,
    as_of_date: date,
    snapshots_path: Path | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    posts_path = source_dir / REL_POSTS_JSON
    if not posts_path.is_file():
        raise FileNotFoundError(f"Required posts.json not found: {posts_path}")

    raw = json.loads(posts_path.read_text(encoding="utf-8"))
    raw_posts = raw.get("posts", [])
    pairs: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_posts, dict):
        pairs = [(str(k), v) for k, v in raw_posts.items() if isinstance(v, dict)]
    elif isinstance(raw_posts, list):
        pairs = [(str(v.get("id") or idx), v) for idx, v in enumerate(raw_posts) if isinstance(v, dict)]
    else:
        raise ValueError(f"Unexpected `posts` container type in {posts_path}: {type(raw_posts)}")

    spike_ids = detect_daily_boost_spikes(snapshots_path)
    sanitized_posts: list[dict[str, Any]] = []
    for key_id, item in pairs:
        pid = str(item.get("id") or key_id).strip()
        raw_date = str(item.get("publish_date") or item.get("date") or "").strip()
        if not raw_date and item.get("publish_time"):
            raw_date = str(item["publish_time"])[:10]
        raw_tags = item.get("tags") or []
        tags = [str(t).strip() for t in raw_tags if str(t).strip()][:6]
        lead = str(item.get("lead_80c") or "").strip() or _make_lead_80c(str(item.get("desc") or ""))
        cl_ratio, sl_ratio, signal = compute_traffic_signals(
            item,
            post_id=pid,
            raw_date=raw_date,
            spike_ids=spike_ids,
            as_of_date=as_of_date,
        )

        sanitized_posts.append(
            {
                "date": raw_date,
                "title": str(item.get("title") or "").strip(),
                "content_type": str(item.get("content_type") or item.get("type") or "").strip(),
                "attr": str(item.get("content_attr") or item.get("attr") or "").strip(),
                "tags": tags,
                "likes": int(item.get("likes") or 0),
                "collects": int(item.get("collects") or 0),
                "comments": int(item.get("comments") or 0),
                "shares": int(item.get("shares") or 0),
                "total_interact": int(item.get("total_interact") or 0),
                "status": str(item.get("status") or "").strip(),
                "lead_80c": lead,
                "legacy_line": str(
                    item.get("content_line")
                    if "content_line" in item
                    else item.get("legacy_line", "")
                ).strip(),
                "collect_like_ratio": cl_ratio,
                "share_like_ratio": sl_ratio,
                "traffic_signal": signal,
            }
        )

    sanitized_posts.sort(key=lambda row: (row["date"], row["title"]), reverse=True)
    return raw, sanitized_posts, spike_ids


def build_posts_published_summary(
    source_dir: Path,
    audit_flags: dict[str, Any],
    *,
    as_of_date: date | None = None,
    snapshots_path: Path | None = None,
) -> str:
    """Build `07_posts_published_summary.json` with strict field whitelist, denoising ratios & legacy_line rename."""
    effective_date = as_of_date or date.today()
    raw, sanitized_posts, spike_ids = _analyze_published_posts(
        source_dir,
        as_of_date=effective_date,
        snapshots_path=snapshots_path,
    )
    audit_flags["posts_published_count"] = len(sanitized_posts)
    audit_flags["posts_stripped_fields"] = list(POSTS_STRIPPED_FIELDS)
    audit_flags["daily_boost_spike_count"] = len(spike_ids)

    account_info = raw.get("account") or {}
    payload = {
        "schema_version": SCHEMA_VERSION,
        "account_name": str(account_info.get("name") or "香港永明金融"),
        "source_updated_at": str(raw.get("updated_at") or ""),
        "post_count": len(sanitized_posts),
        "legacy_line_warning": (
            "legacy_line 为 2026 历史旧栏目分类，严禁用于 2027 新稿栏目命名；"
            "新稿必须严格使用五大官方栏目（家业有明方 / 保障有明解 / 思考有明见 / 时间有明迹 / 新事有明讯）。"
        ),
        "posts": sanitized_posts,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def build_performance_signals_md(
    sanitized_posts: list[dict[str, Any]],
    *,
    as_of_date: date,
) -> str:
    """Build compact `09_performance_signals.md` (~500-700 tok) strictly for /angle topic & pitfall hints."""
    organic_high = [p for p in sanitized_posts if p.get("traffic_signal") == "organic_high_save"]
    organic_high.sort(
        key=lambda r: (float(r.get("collect_like_ratio") or 0), int(r.get("collects") or 0)),
        reverse=True,
    )
    top_organic = organic_high[:5]

    boosted = [p for p in sanitized_posts if p.get("traffic_signal") == "suspected_boost"]
    boosted.sort(
        key=lambda r: (float(r.get("collect_like_ratio") or 0), -int(r.get("likes") or 0))
    )
    top_boosted = boosted[:3]

    lines = [
        f"# 近期实发数据去噪信号（更新至 {as_of_date.isoformat()}）",
        "",
        "> **使用边界（必读）**：本文件**仅用于选题方向与标题避坑参考**，**严禁模仿历史旧帖或公关公告栏文风**。",
        "> 系统已按「藏赞比 = 收藏 ÷ 点赞」与每日增速尖峰自动区分高净值真干货与疑似投流/大节点放大帖。",
        "",
        "## 一、高藏赞比真干货方向 Top 5（自然留存强）",
        "",
    ]
    if top_organic:
        for i, p in enumerate(top_organic, start=1):
            lines.append(
                f"{i}. **{p['title']}**（藏赞比 `{p['collect_like_ratio']:.2f}`｜收藏 {p['collects']} · 转发 {p['shares']} · 点赞 {p['likes']}）"
            )
    else:
        lines.append("- 暂无达到阈值（likes ≥ 30 且藏赞比 ≥ 0.40）的高留存样本。")

    lines.extend(
        [
            "",
            "## 二、高赞低藏反面提醒 Top 3（疑似投流 / 大节点公告感）",
            "",
        ]
    )
    if top_boosted:
        for i, p in enumerate(top_boosted, start=1):
            lines.append(
                f"{i}. **{p['title']}**（点赞 {p['likes']} · 收藏仅 {p['collects']} · 藏赞比 `{p['collect_like_ratio']:.2f}`）— 切口避免写成活动盛况/公告栏回顾。"
            )
    else:
        lines.append("- 暂无疑似投流或高赞低藏尖峰样本。")

    lines.extend(
        [
            "",
            "## 三、给选题与切口的启示",
            "- 高净值读者更愿意为「认知框架 / 自查清单 / 家庭决策真问题」默默收藏，而非单纯的热闹盛况。",
            "- 以上老帖数据只负责筛方向，**成稿语感与结构仍严格对齐 2027「一本家庭财富刊物」新标准**。",
            "",
        ]
    )
    return "\n".join(lines)


def build_hnw_strategy_synthesis(source_dir: Path, audit_flags: dict[str, Any]) -> str:
    """Build `08_hnw_strategy_synthesis.md` with prominent inline lint banner on `全球最大`."""
    synth_path = source_dir / REL_HNW_SYNTHESIS
    if not synth_path.is_file():
        raise FileNotFoundError(f"Required HNW synthesis file not found: {synth_path}")

    raw = synth_path.read_text(encoding="utf-8")
    cleaned = re.sub(r"/Users/[A-Za-z0-9._-]+/[^\s`)\]]+", "[已脱敏内部路径]", raw).strip()

    banner = "\n".join(
        [
            "> **[INTERNAL STRATEGY REFERENCE · 外发合规硬提示]**",
            "> 本文件仅供内部团队理解 35–55 岁高净值家庭核心洞察与传播设计逻辑，**不可直接原文照搬为对外文案**。",
            "> ⚠️ **合规 LINT 必改提醒**：下文中引用 BCG 报告时出现的「**全球最大**跨境财富中心」触发小红书广告法绝对化禁词「最大」，"
            "凡落入对外文案、标题或图卡时，**必须改写为「位居全球前列」**（例：香港跨境财富管理规模约 2.9 万亿美元，位居全球前列）；"
            "引用永明亚洲研究数据（如 59%）须同步补全「覆盖亚洲六地，不含中国内地」与子组分母说明。",
            "",
            "---",
            "",
        ]
    )
    return banner + cleaned + "\n"


def scan_for_leaks(files: dict[str, str], *, mode: str = "internal") -> list[LeakFinding]:
    """Fail-closed leak scanner for internal KB or anonymized external brief pack."""
    if mode not in {"internal", "external"}:
        raise ValueError(f"Unsupported leak scan mode: {mode}")

    rules: list[tuple[str, re.Pattern[str]]] = list(INTERNAL_LEAK_RULES)
    if mode == "external":
        rules.extend(EXTERNAL_EXTRA_LEAK_RULES)

    findings: list[LeakFinding] = []
    for filename, content in sorted(files.items()):
        if mode == "external" and filename not in set(EXTERNAL_PACK_ALLOWED_FILES) | {"manifest.json"}:
            findings.append(
                LeakFinding(
                    filename=filename,
                    rule_id="EXTERNAL_FORBIDDEN_FILE",
                    severity="FATAL",
                    line=1,
                    match=filename,
                    snippet=f"File {filename!r} is not allowed in external brief pack.",
                )
            )
            continue

        for line_no, line_text in enumerate(content.splitlines(), start=1):
            for rule_id, pattern in rules:
                for match in pattern.finditer(line_text):
                    matched_str = match.group(0)
                    # Redact secret values in diagnostics
                    display_match = (
                        f"{matched_str[:6]}***" if rule_id.startswith("SECRET_") else matched_str
                    )
                    snippet = line_text.strip()
                    if len(snippet) > 120:
                        snippet = snippet[:117] + "..."
                    if rule_id.startswith("SECRET_"):
                        snippet = snippet.replace(matched_str, display_match)
                    findings.append(
                        LeakFinding(
                            filename=filename,
                            rule_id=rule_id,
                            severity="FATAL",
                            line=line_no,
                            match=display_match,
                            snippet=snippet,
                        )
                    )
    return findings


def build_manifest(
    files: dict[str, str],
    *,
    pack_type: str,
    source_dir: Path,
    as_of_date: date,
    audit_flags: dict[str, Any],
) -> dict[str, Any]:
    """Generate `manifest.json` metadata with SHA-256 checksums, byte sizes, and token estimates."""
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    total_chars = 0
    total_tokens = 0

    for filename in sorted(files.keys()):
        if filename == "manifest.json":
            continue
        content = files[filename]
        raw_bytes = content.encode("utf-8")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        size_bytes = len(raw_bytes)
        chars = len(content)
        est_tokens = estimate_tokens(content)

        total_bytes += size_bytes
        total_chars += chars
        total_tokens += est_tokens
        entries.append(
            {
                "filename": filename,
                "sha256": sha256,
                "bytes": size_bytes,
                "chars": chars,
                "estimated_tokens": est_tokens,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "pack_type": pack_type,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "source_dir_name": source_dir.name,
        "files": entries,
        "totals": {
            "file_count": len(entries),
            "total_bytes": total_bytes,
            "total_chars": total_chars,
            "total_estimated_tokens": total_tokens,
        },
        "source_audit_flags": audit_flags,
    }


def build_internal_kb(
    source_dir: Path,
    *,
    as_of_date: date | None = None,
    snapshots_path: Path | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Build all 9 content files + `manifest.json` in memory and run fail-closed internal leak scan."""
    effective_date = as_of_date or date.today()
    effective_snapshots = snapshots_path if snapshots_path is not None else DEFAULT_SNAPSHOTS_PATH
    audit_flags: dict[str, Any] = {
        "fact_sheet_fixed_records": [],
        "fact_sheet_split_records": [],
        "fact_sheet_dropped_records": [],
        "fact_sheet_expired_redline_records": [],
        "corrupted_wecom_json_cleaned": 0,
        "demo_135_to_130_fixes": 0,
        "golden_posts_loaded": 0,
        "posts_published_count": 0,
        "posts_stripped_fields": [],
        "daily_boost_spike_count": 0,
        "skill_fallbacks_used": [],
        "leak_scan_passed": False,
    }

    raw_ledger, sanitized_posts, spike_ids = _analyze_published_posts(
        source_dir,
        as_of_date=effective_date,
        snapshots_path=effective_snapshots,
    )
    audit_flags["posts_published_count"] = len(sanitized_posts)
    audit_flags["posts_stripped_fields"] = list(POSTS_STRIPPED_FIELDS)
    audit_flags["daily_boost_spike_count"] = len(spike_ids)
    account_info = raw_ledger.get("account") or {}
    posts_summary_json = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "account_name": str(account_info.get("name") or "香港永明金融"),
            "source_updated_at": str(raw_ledger.get("updated_at") or ""),
            "post_count": len(sanitized_posts),
            "legacy_line_warning": (
                "legacy_line 为 2026 历史旧栏目分类，严禁用于 2027 新稿栏目命名；"
                "新稿必须严格使用五大官方栏目（家业有明方 / 保障有明解 / 思考有明见 / 时间有明迹 / 新事有明讯）。"
            ),
            "posts": sanitized_posts,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"

    files: dict[str, str] = {
        "01_brand_facts_verified.md": build_brand_facts_verified(source_dir, audit_flags),
        "02_compliance_redlines.md": build_compliance_redlines(source_dir, audit_flags),
        "03_brand_voice.md": build_brand_voice(source_dir, audit_flags),
        "04_editorial_positioning_5columns.md": build_editorial_positioning(
            source_dir, audit_flags
        ),
        "05_qc_rubric.md": build_qc_rubric(
            source_dir, audit_flags, include_internal_evidence=True
        ),
        "06_column_demos_sanitized.md": build_column_demos_sanitized(
            source_dir, audit_flags, as_of_date=effective_date
        ),
        "07_posts_published_summary.json": posts_summary_json,
        "08_hnw_strategy_synthesis.md": build_hnw_strategy_synthesis(source_dir, audit_flags),
        "09_performance_signals.md": build_performance_signals_md(
            sanitized_posts, as_of_date=effective_date
        ),
    }

    findings = scan_for_leaks(files, mode="internal")
    if findings:
        raise LeakScanError("internal", findings)

    audit_flags["leak_scan_passed"] = True
    manifest = build_manifest(
        files,
        pack_type="internal_kb",
        source_dir=source_dir,
        as_of_date=effective_date,
        audit_flags=audit_flags,
    )
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"

    # Also verify manifest itself passes internal leak scan
    manifest_findings = scan_for_leaks({"manifest.json": files["manifest.json"]}, mode="internal")
    if manifest_findings:
        raise LeakScanError("internal", manifest_findings)

    return files, manifest


def build_external_pack(
    internal_files: dict[str, str],
    *,
    source_dir: Path,
    as_of_date: date,
    internal_audit_flags: dict[str, Any],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Derive anonymized external brief pack from internal KB and run fail-closed external leak scan."""
    ext_files: dict[str, str] = {
        "01_brand_facts_verified.md": internal_files["01_brand_facts_verified.md"],
        "02_compliance_redlines.md": internal_files["02_compliance_redlines.md"],
        "03_brand_voice.md": internal_files["03_brand_voice.md"],
        "04_editorial_positioning_5columns.md": internal_files[
            "04_editorial_positioning_5columns.md"
        ],
        "05_qc_rubric.md": strip_internal_qc_section(internal_files["05_qc_rubric.md"]),
        "06_column_demos_sanitized.md": internal_files["06_column_demos_sanitized.md"],
    }

    findings = scan_for_leaks(ext_files, mode="external")
    if findings:
        raise LeakScanError("external", findings)

    ext_audit_flags = {
        "derived_from": "internal_kb",
        "stripped_files": [
            "07_posts_published_summary.json",
            "08_hnw_strategy_synthesis.md",
            "09_performance_signals.md",
        ],
        "qc_internal_evidence_anonymized": True,
        "demo_135_to_130_fixes": internal_audit_flags.get("demo_135_to_130_fixes", 0),
        "leak_scan_passed": True,
    }
    manifest = build_manifest(
        ext_files,
        pack_type="external_brief_pack",
        source_dir=source_dir,
        as_of_date=as_of_date,
        audit_flags=ext_audit_flags,
    )
    ext_files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"

    manifest_findings = scan_for_leaks({"manifest.json": ext_files["manifest.json"]}, mode="external")
    if manifest_findings:
        raise LeakScanError("external", manifest_findings)

    return ext_files, manifest


def write_directory_atomic(output_dir: Path, files: dict[str, str]) -> None:
    """Atomically write all KB files into `output_dir` via a sibling temporary staging directory."""
    output_dir = output_dir.expanduser().resolve()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}.tmp.", dir=str(output_dir.parent)))
    backup_dir: Path | None = None
    try:
        for filename, content in sorted(files.items()):
            target = tmp_dir / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        if output_dir.exists():
            backup_dir = output_dir.parent / f".{output_dir.name}.bak.{os.getpid()}"
            if backup_dir.exists():
                shutil.rmtree(backup_dir)
            output_dir.rename(backup_dir)

        tmp_dir.rename(output_dir)
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if backup_dir and backup_dir.exists() and not output_dir.exists():
            backup_dir.rename(output_dir)
        raise


def write_external_pack(target_path: Path, files: dict[str, str]) -> None:
    """Write external brief pack to either a `.zip` archive or a directory atomically."""
    resolved = target_path.expanduser().resolve()
    if resolved.suffix.lower() == ".zip":
        resolved.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".extpack.", suffix=".zip", dir=str(resolved.parent))
        os.close(fd)
        tmp_zip = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                for filename in sorted(files.keys()):
                    zf.writestr(f"sunlife_external_brief_pack/{filename}", files[filename].encode("utf-8"))
            tmp_zip.replace(resolved)
        except Exception:
            tmp_zip.unlink(missing_ok=True)
            raise
    else:
        write_directory_atomic(resolved, files)


def build_push_commands(
    local_dir: Path,
    *,
    ssh_key: Path = DEFAULT_SSH_KEY,
    remote_host: str = DEFAULT_REMOTE_HOST,
    remote_dir: str = DEFAULT_REMOTE_DIR,
    staging_suffix: str | None = None,
) -> tuple[list[str], list[str], str]:
    """Construct atomic rsync + remote mv swap commands."""
    key_path = ssh_key.expanduser()
    clean_remote = remote_dir.rstrip("/")
    suffix = staging_suffix or f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.getpid()}"
    staging_dir = f"{clean_remote}.staging.{suffix}"
    ssh_transport = f"ssh -i {key_path} -o BatchMode=yes -o StrictHostKeyChecking=accept-new"

    rsync_cmd = [
        "rsync",
        "-az",
        "--delete",
        "-e",
        ssh_transport,
        f"{local_dir.expanduser().resolve()}/",
        f"{remote_host}:{staging_dir}/",
    ]
    swap_script = (
        f"set -euo pipefail; "
        f"rm -rf '{clean_remote}.prev'; "
        f"if [ -d '{clean_remote}' ]; then mv '{clean_remote}' '{clean_remote}.prev'; fi; "
        f"mv '{staging_dir}' '{clean_remote}'; "
        f"rm -rf '{clean_remote}.prev'"
    )
    ssh_swap_cmd = [
        "ssh",
        "-i",
        str(key_path),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        remote_host,
        swap_script,
    ]
    return rsync_cmd, ssh_swap_cmd, staging_dir


def push_kb_atomic(
    local_dir: Path,
    *,
    ssh_key: Path = DEFAULT_SSH_KEY,
    remote_host: str = DEFAULT_REMOTE_HOST,
    remote_dir: str = DEFAULT_REMOTE_DIR,
) -> None:
    """Atomically sync staged KB to Tencent Cloud using staging dir + atomic `mv`."""
    resolved_dir = local_dir.expanduser().resolve()
    if not (resolved_dir / "manifest.json").is_file():
        raise FileNotFoundError(f"Refusing push: manifest.json missing in {resolved_dir}")

    # Fail-closed verification of staged files on disk before touching network
    disk_files = {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted(resolved_dir.iterdir())
        if p.is_file()
    }
    findings = scan_for_leaks(disk_files, mode="internal")
    if findings:
        raise LeakScanError("internal", findings)

    rsync_cmd, ssh_swap_cmd, _ = build_push_commands(
        resolved_dir,
        ssh_key=ssh_key,
        remote_host=remote_host,
        remote_dir=remote_dir,
    )
    subprocess.run(rsync_cmd, check=True)
    subprocess.run(ssh_swap_cmd, check=True)


def _format_manifest_summary(label: str, manifest: dict[str, Any]) -> str:
    lines = [f"=== {label} ({manifest['pack_type']}, schema {manifest['schema_version']}) ==="]
    for item in manifest["files"]:
        lines.append(
            f"  - {item['filename']:<38s} {item['bytes']:>7,d} B  ~{item['estimated_tokens']:>6,d} tok  sha256={item['sha256'][:12]}"
        )
    totals = manifest["totals"]
    lines.append(
        f"  TOTAL: {totals['file_count']} files | {totals['total_bytes']:,d} B | ~{totals['total_estimated_tokens']:,d} tok"
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build and sanitize the Sun Life Content Studio Knowledge Base."
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=DEFAULT_SOURCE_DIR,
        help=f"Read-only Sun Life domain assets root (default: {DEFAULT_SOURCE_DIR})",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Local KB staging output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--export-external-pack",
        type=Path,
        default=None,
        help="Optional output directory or .zip path for an anonymized freelance-writer brief pack",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Atomically rsync staged KB to Tencent Cloud via ~/.ssh/macmini_tencent",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate sources and fail-closed leak scanners without writing or pushing",
    )
    parser.add_argument(
        "--as-of-date",
        type=str,
        default=None,
        help="Optional ISO date override (YYYY-MM-DD) for deterministic date-sensitive rules",
    )
    parser.add_argument(
        "--snapshots-path",
        type=Path,
        default=DEFAULT_SNAPSHOTS_PATH,
        help=f"Optional SLHK daily snapshots JSONL for spike detection (default: {DEFAULT_SNAPSHOTS_PATH})",
    )
    parser.add_argument(
        "--ssh-key",
        type=Path,
        default=DEFAULT_SSH_KEY,
        help=f"SSH key used only when --push is set (default: {DEFAULT_SSH_KEY})",
    )
    parser.add_argument(
        "--remote-host",
        type=str,
        default=DEFAULT_REMOTE_HOST,
        help=f"Remote host used only when --push is set (default: {DEFAULT_REMOTE_HOST})",
    )
    parser.add_argument(
        "--remote-dir",
        type=str,
        default=DEFAULT_REMOTE_DIR,
        help=f"Remote target dir used only when --push is set (default: {DEFAULT_REMOTE_DIR})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    effective_date = date.fromisoformat(args.as_of_date) if args.as_of_date else date.today()
    source_dir = args.source_dir.expanduser()

    try:
        internal_files, internal_manifest = build_internal_kb(
            source_dir,
            as_of_date=effective_date,
            snapshots_path=args.snapshots_path,
        )
        external_files: dict[str, str] | None = None
        external_manifest: dict[str, Any] | None = None
        if args.export_external_pack is not None:
            external_files, external_manifest = build_external_pack(
                internal_files,
                source_dir=source_dir,
                as_of_date=effective_date,
                internal_audit_flags=internal_manifest["source_audit_flags"],
            )
    except LeakScanError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        for finding in exc.findings:
            print(f"  {json.dumps(asdict(finding), ensure_ascii=False)}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: KB export failed: {exc}", file=sys.stderr)
        return 1

    print(_format_manifest_summary("Internal Team KB", internal_manifest))
    if external_manifest is not None:
        print(_format_manifest_summary("External Anonymized Brief Pack", external_manifest))

    if args.dry_run:
        print("DRY-RUN: All sources validated and fail-closed leak scanners passed. No files written.")
        return 0

    write_directory_atomic(args.output_dir, internal_files)
    print(f"Wrote internal KB -> {args.output_dir.expanduser().resolve()}")

    if args.export_external_pack is not None and external_files is not None:
        write_external_pack(args.export_external_pack, external_files)
        print(f"Wrote external brief pack -> {args.export_external_pack.expanduser().resolve()}")

    if args.push:
        push_kb_atomic(
            args.output_dir,
            ssh_key=args.ssh_key,
            remote_host=args.remote_host,
            remote_dir=args.remote_dir,
        )
        print(f"Atomically pushed KB -> {args.remote_host}:{args.remote_dir}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
