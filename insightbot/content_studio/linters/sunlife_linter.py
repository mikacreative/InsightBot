"""17-Rule Deterministic Compliance & Brand Linter for Sun Life HK RedNote Content.

Pure-Python (<10ms) pre/post-check engine covering rules L01-L17.
RED verdicts are deterministic hard blocks and CANNOT be downgraded by LLM output.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import re
import time
from typing import Any, Literal

Severity = Literal["RED", "YELLOW"]
Verdict = Literal["RED", "YELLOW", "GREEN"]

EILEEN_GU_EXPIRY_DATE = dt.date(2026, 11, 27)
ANNIVERSARY_135_DATE = dt.date(2027, 2, 22)

# Verified figures from 01_brand_facts_verified.md
DEFAULT_VERIFIED_NUMBERS: frozenset[str] = frozenset(
    {
        "52%",
        "59%",
        "77%",
        "97%",
        "56%",
        "47%",
        "44%",
        "42%",
        "1.60万亿",
        "1.6万亿",
        "8.83万亿",
        "2.9万亿",
        "n=600",
        "n=102",
    }
)

# L01 exemptions
_ORDINAL_DIYI_EXEMPTIONS: tuple[str, ...] = (
    "第一步",
    "第一时间",
    "第一次",
    "第一笔",
    "第一眼",
    "第一屏",
    "第一刀",
    "第一份",
)
_ZUI_YELLOW_EXEMPTIONS: tuple[str, ...] = (
    "最近",
    "最后",
    "最终",
    "最初",
    "最先",
    "最少",
)

# Compiled patterns
_RE_L01_HARD_ABS = re.compile(
    r"(?:稳赚|零风险|保本保息|绝对安全|全港第一|全球第一|世界第一|行业第一|"
    r"全球最大|最大|最稳妥|最好|最佳|最高收益|最全面|顶级|顶尖|唯一|绝对)"
)
_RE_L01_BAOZHENG = re.compile(r"保证")
_RE_L01_DIYI = re.compile(r"第一")
_RE_L01_ADVERBIAL_ZUI = re.compile(r"最[\u4e00-\u9fff]{1,2}")

_RE_L02_1892_CANADA = re.compile(
    r"(?:1892\s*年?[^，。；,;\n]{0,8}(?:始于|创立|成立|起源|发源)[^，。；,;\n]{0,6}加拿大|"
    r"加拿大[^，。；,;\n]{0,6}1892\s*年?(?!\s*(?:扎根|进入|入驻|来到|落地|设立)?香港)|"
    r"1892\s*年?[^，。；,;\n]{0,6}多伦多)"
)
_RE_L02_TORONTO_FOUNDING = re.compile(
    r"(?:1865\s*年?[^，。；,;\n]{0,6}(?:创立|始于|成立|起源|发源)[^，。；,;\n]{0,4}(?:加拿大)?多伦多|"
    r"1865\s*年?[^，。；,;\n]{0,4}(?:加拿大)?多伦多(?:创立|成立|起源)|"
    r"(?:创立|始于|成立|起源|发源)于(?:加拿大)?多伦多)"
)

_RE_L03_DEPRECATED = re.compile(
    r"(?:会客厅|旗舰店|家有明方|岁月有铭记|岁月有明迹|时间博物馆|"
    r"Sun\s*Life\s*Financial|Sunlife\s*Financial)",
    re.I,
)
_RE_L03_META_CONTEXT = re.compile(r"(?:停用|勿用|禁用|已弃用|不要用|不得使用|原名|已升级为|替换为)")
_RE_PROHIBITION_META = re.compile(
    r"(?:合规(?:红线|提醒|注意|避雷|要点|底线|提示)|避雷提醒|"
    r"严禁(?:提及|使用|写|出现|点名|承诺|暗示)|"
    r"禁止(?:提及|使用|写|出现|点名|承诺|暗示)|"
    r"切忌|不要(?:写|提|点名|出现|承诺)|勿用|禁用|停用|"
    r"避免(?:提及|使用|写|出现|点名|承诺)|"
    r"不可(?:提及|使用|写|出现|点名|承诺)|"
    r"不得(?:提及|使用|写|出现|点名|承诺))"
)
_RE_BAOZHENG_NEG_PREFIX = re.compile(
    r"(?:(?:非|不|无|未|并不|并非)|(?:不构成|不作|不提供|不代表)[^，。；,;\n]{0,8})$"
)

_RE_L04_DIVIDEND = re.compile(r"(?:分红|红利|派息|实现率|复归红利|终期红利)")
_RE_L04_NON_GUARANTEED = re.compile(r"非保证")

_RE_L05_ASIA_TRIGGER = re.compile(
    r"(?:52%|59%|77%|永明亚洲|Retirement\s+Reimagined|Passing\s+the\s+Torch|亚洲财富传承)",
    re.I,
)
_RE_L05_EX_MAINLAND = re.compile(r"(?:不含(?:中国)?内地|亚洲六地|亚洲六个市场|6\s*个亚洲市场)")
_RE_L05_CHINA_MISATTRIB = re.compile(r"中国(?:父母|家长|家庭|受访者|内地)[^，。；,;\n]{0,8}(?:52%|59%|77%)")

_RE_L06_EILEEN = re.compile(r"(?:谷爱凌|Eileen\s*Gu)", re.I)
_RE_L06_ENDORSE = re.compile(r"(?:代言|大使|品牌形象|形象大使)")

_RE_L07_CLAIM_CTX = re.compile(r"(?:理赔|获赔|赔付|核赔|赔案)")
_RE_L07_PII_1 = re.compile(
    r"\d{2}\s*岁.{0,14}(?:北京|上海|深圳|广州|杭州|成都|香港|新加坡|苏州|南京).{0,14}"
    r"(?:先生|女士|总|经理|高管|医生|工程师|科技|创始人|律师|教授)"
)
_RE_L07_PII_2 = re.compile(
    r"(?:北京|上海|深圳|广州|杭州|成都|香港|新加坡|苏州|南京).{0,14}\d{2}\s*岁.{0,14}"
    r"(?:先生|女士|总|经理|高管|医生|工程师|科技|创始人|律师|教授)"
)
_RE_L07_TIMING = re.compile(
    r"(?:必然获赔|一定赔|保证赔|秒赔|[1-7一二三四五六七]\s*(?:天|日|小时)(?:内)?(?:快速)?(?:到账|获赔|赔付|理赔完成))"
)

_RE_L08_SLOGAN_PUNCT = re.compile(r"Making\s+life\s+brighter[.!。！?？]", re.I)
_RE_L08_LOWER_CLIENT = re.compile(r"(?<![A-Za-z])clients?(?![A-Za-z])")
_RE_L08_SP_AA_MINUS = re.compile(r"(?:标普|S&P|评级)[^。\n]{0,12}AA-")
_RE_L08_SP_AA = re.compile(r"(?:标普(?:全球)?|S&P)[^。\n]{0,16}(?<![A-Za-z])AA(?![A-Za-z-])", re.I)
_RE_L08_HK_ENTITY = re.compile(r"(?:香港永明金融有限公司|香港永明|Sun\s*Life\s*Hong\s*Kong)", re.I)
_RE_L08_AA_UPGRADE = re.compile(r"(?:由|从)?\s*AA-\s*(?:上调|升|调升)至\s*AA")
_RE_L08_135_YEARS = re.compile(r"(?:逾|超过)\s*135\s*年")
_RE_L08_OLD_FONTS = re.compile(r"\b(?:Agenda|Giovanni)\b")

_RE_L09_SERIOUS_CTX = re.compile(r"(?:理赔|身故|保单条款|致歉|抱歉|癌症|重疾|危疾)")
_RE_L09_EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")

_RE_L10_PRODUCT_PUSH = re.compile(
    r"(?:年化\s*\d+(?:\.\d+)?%|IRR\s*\d+(?:\.\d+)?%?|费率表|推荐购买|强烈推荐|私信发方案|私信领方案|加微信发计划书)",
    re.I,
)

_RE_L11_NUMBER = re.compile(r"(?:n\s*=\s*\d+|\d+(?:\.\d+)?\s*(?:万亿|亿)|\d+(?:\.\d+)?%)", re.I)

_RE_L12_APOLOGY_CTX = re.compile(r"(?:致歉|抱歉|对不起|\bsorry\b|\bapolog(?:y|ize|ise|ies)\b)", re.I)
_RE_L12_PROMO = re.compile(r"(?:推荐|新品|优惠|计划|\bplan\b|\boffer\b|\bcheck\s+out\b)", re.I)
_RE_L12_DEFENSIVE = re.compile(
    r"(?:please\s+accept\s+(?:my|our)\s+apolog|sorry\s+you\s+feel|系统原因|系统延迟)",
    re.I,
)

_RE_L13_RED = re.compile(
    r"(?:death\s+claims?|commit(?:ted|ting)?\s+suicide|please\s+accept\s+(?:our|my)\s+condolences)",
    re.I,
)
_RE_L13_YELLOW = re.compile(
    r"(?:\btribe\b|\bgrandfathered\b|\bblacklisted?\b|land\s+and\s+expand|\b(?:guys|girls)\b)",
    re.I,
)

_RE_L14_CERTAINTY = re.compile(r"(?:永明|百年名企|保单|分红|收益|回报)[^，。；,;\n]{0,8}确定性")
_RE_L14_APPROX_130 = re.compile(r"约\s*130\s*年")

_RE_L15_HK_160 = re.compile(r"(?:香港永明|Sun\s*Life\s*永明[^，。；,;\n]{0,6}香港|扎根香港)[^，。；,;\n]{0,8}(?:逾|超过|近|约)?\s*160\s*(?:余)?年", re.I)
_RE_L15_GROUP_130 = re.compile(r"(?:永明金融集团|永明集团|加拿大)[^，。；,;\n]{0,8}(?:逾|超过|近|约)?\s*13[0-5]\s*(?:余)?年")

_RE_L16_AGENT_VOICE = re.compile(r"(?:我经手的(?:赔案|理赔|案例)|我的(?:一位|一个)?客户|我有个客户|我做过的赔案)")

_RE_L17_JOINT_CTX = re.compile(r"(?:CBNData|财新|BCG|胡润|汇丰)", re.I)
_RE_L17_COLLECT = re.compile(r"(?:永明(?:收集|采集)|永明调研了.{0,10}(?:用户|客户)数据|收集.{0,8}(?:用户|受访者)?数据|采集.{0,8}数据)")
_RE_L17_SOLE_REPORT = re.compile(r"永明(?:调研|发布|推出).{0,10}(?:报告|白皮书|数据)")
_RE_L17_PARTNER_ATTR = re.compile(r"(?:联合|携手|合作|共同|调研机构|研究机构|由.{1,12}调研)")

_RE_L18_COMPETITOR = re.compile(
    r"(?:友邦|保诚|富卫|宏利|安盛|(?<![A-Za-z])(?:AIA|Prudential|FWD|Manulife|AXA)(?![A-Za-z]))",
    re.I,
)


@dataclass(frozen=True)
class LintFinding:
    rule_id: str
    severity: Severity
    matched: str
    snippet: str
    message: str
    fix_hint: str
    line: int = 1
    start: int = 0
    end: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "matched": self.matched,
            "snippet": self.snippet,
            "message": self.message,
            "fix_hint": self.fix_hint,
            "line": self.line,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class LintReport:
    verdict: Verdict
    findings: tuple[LintFinding, ...]
    summary: dict[str, Any]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "findings": [f.to_dict() for f in self.findings],
            "summary": dict(self.summary),
            "elapsed_ms": self.elapsed_ms,
        }

    def to_markdown(self) -> str:
        badge = {
            "RED": "🔴 RED（阻断项，不可直接送审）",
            "YELLOW": "🟡 YELLOW（建议修订/待核项）",
            "GREEN": "🟢 GREEN（规则预检通过）",
        }[self.verdict]
        lines = [
            f"### 确定性合规预检结果：{badge}",
            f"- 命中统计：RED `{self.summary['red_count']}` 项 · YELLOW `{self.summary['yellow_count']}` 项（耗时 `{self.elapsed_ms:.2f}ms`）",
        ]
        if not self.findings:
            lines.append("- 未触发 L01–L18 确定性红黄线。")
            return "\n".join(lines)
        lines.append("")
        lines.append("| 严重度 | 规则 | 命中片段 | 风险说明 | 建议改法 |")
        lines.append("|---|---|---|---|---|")
        for f in self.findings:
            sev = "🔴 RED" if f.severity == "RED" else "🟡 YELLOW"
            matched = f.matched.replace("|", "\\|").replace("\n", " ")
            msg = f.message.replace("|", "\\|")
            hint = f.fix_hint.replace("|", "\\|")
            lines.append(f"| {sev} | `{f.rule_id}` | `{matched}` | {msg} | {hint} |")
        return "\n".join(lines)


def _line_number(text: str, pos: int) -> int:
    return text.count("\n", 0, max(0, pos)) + 1


def _snippet(text: str, start: int, end: int, radius: int = 24) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return text[lo:hi].replace("\n", " ").strip()


def _line_at(text: str, pos: int) -> str:
    lo = text.rfind("\n", 0, pos)
    hi = text.find("\n", pos)
    return text[lo + 1 : len(text) if hi == -1 else hi]


def _is_prohibition_meta_line(line_text: str) -> bool:
    """Return True when a line is an explicit compliance reminder or prohibition instruction."""
    return bool(_RE_PROHIBITION_META.search(line_text or ""))


def _normalize_number(token: str) -> str:
    return re.sub(r"\s+", "", token).lower()


def _extract_numbers(text: str) -> set[str]:
    if not text:
        return set()
    return {_normalize_number(m.group(0)) for m in _RE_L11_NUMBER.finditer(text)}


def _overlaps(span: tuple[int, int], spans: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(not (e <= os_ or s >= oe_) for os_, oe_ in spans)


def lint_sunlife(
    text: str,
    *,
    source_text: str = "",
    verified_kb_text: str = "",
    reference_date: dt.date | None = None,
) -> LintReport:
    """Run all 17 Sun Life compliance & brand rules deterministically in <10ms."""
    started = time.perf_counter()
    body = text or ""
    today = reference_date or dt.date.today()
    findings: list[LintFinding] = []

    def add(
        rule_id: str,
        severity: Severity,
        matched: str,
        start: int,
        end: int,
        message: str,
        fix_hint: str,
    ) -> None:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                severity=severity,
                matched=matched,
                snippet=_snippet(body, start, end),
                message=message,
                fix_hint=fix_hint,
                line=_line_number(body, start),
                start=start,
                end=end,
            )
        )

    # ---------------- L01: Regulatory Absolutes (RED) & Adverbial 最 (YELLOW) ----------------
    l01_red_spans: list[tuple[int, int]] = []

    for m in _RE_L01_HARD_ABS.finditer(body):
        if _is_prohibition_meta_line(_line_at(body, m.start())):
            continue
        l01_red_spans.append(m.span())
        add(
            "L01_BANNED_ABS",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "命中广告法/小红书违禁绝对化用语。",
            "改用客观中性表达（如「位居市场前列」「稳健」「长期规划」），避免绝对化排名或收益承诺。",
        )

    for m in _RE_L01_BAOZHENG.finditer(body):
        s, e = m.span()
        if _overlaps((s, e), l01_red_spans):
            continue
        if _is_prohibition_meta_line(_line_at(body, s)):
            continue
        # Exempt regulatory contrast & genuine negative disclaimers
        prefix_window = body[max(0, s - 14) : s]
        if _RE_BAOZHENG_NEG_PREFIX.search(prefix_window):
            continue
        if body[s : s + 5] == "保证与非保":
            continue
        if body[s : s + 4] == "保证利益" or body[s : s + 6] == "保证现金价值":
            continue
        l01_red_spans.append((s, e))
        add(
            "L01_BANNED_ABS",
            "RED",
            m.group(0),
            s,
            e,
            "单独使用「保证」易构成监管禁止的绝对收益/保障承诺。",
            "仅可在法规对照语境使用「保证与非保证」「保证利益」「保证现金价值」或「非保证」。",
        )

    for m in _RE_L01_DIYI.finditer(body):
        s, e = m.span()
        if _overlaps((s, e), l01_red_spans):
            continue
        if _is_prohibition_meta_line(_line_at(body, s)):
            continue
        if any(body.startswith(ex, s) for ex in _ORDINAL_DIYI_EXEMPTIONS):
            continue
        l01_red_spans.append((s, e))
        add(
            "L01_BANNED_ABS",
            "RED",
            m.group(0),
            s,
            e,
            "命中「第一」类排他性宣传红线。",
            "序数表达仅豁免「第一步/第一时间/第一次/第一笔/第一眼/第一屏/第一刀/第一份」；排名请改为「位居市场前列」。",
        )

    for m in _RE_L01_ADVERBIAL_ZUI.finditer(body):
        s, e = m.span()
        if _overlaps((s, e), l01_red_spans):
            continue
        tok = m.group(0)
        if any(tok.startswith(ex) for ex in _ZUI_YELLOW_EXEMPTIONS):
            continue
        add(
            "L01_YELLOW_ADVERBIAL_ZUI",
            "YELLOW",
            tok,
            s,
            e,
            "口语副词「最+词」虽非硬性排他宣传，但小红书广告审核偶有误判风险。",
            "建议按语境替换为「很/颇为/尤为/较难」等更克制的表达。",
        )

    # ---------------- L02: 1892 Canada & Wrong Founding City (RED) ----------------
    for m in _RE_L02_1892_CANADA.finditer(body):
        if _is_prohibition_meta_line(_line_at(body, m.start())):
            continue
        add(
            "L02_FACT_1892_CANADA",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "品牌历史年份事实错误：1892 年是扎根香港年份，非创立于加拿大年份。",
            "修正为「1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；1892 年扎根香港」。",
        )
    for m in _RE_L02_TORONTO_FOUNDING.finditer(body):
        if _is_prohibition_meta_line(_line_at(body, m.start())):
            continue
        add(
            "L02_FACT_1892_CANADA",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "永明 1865 年创立地为加拿大蒙特利尔，多伦多为后来设立的全球总部城市。",
            "修正为「1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；1892 年扎根香港」。",
        )

    # ---------------- L03: Deprecated Terms (RED) ----------------
    for m in _RE_L03_DEPRECATED.finditer(body):
        line_text = _line_at(body, m.start())
        if _RE_L03_META_CONTEXT.search(line_text) or _is_prohibition_meta_line(line_text):
            continue
        add(
            "L03_DEPRECATED_TERMS",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "使用了已停用的旧栏目名、旧定位词或旧英文品牌名。",
            "替换为「家庭财富刊物」「家业有明方」「时间有明迹」「Sunlife」或「Sun Life永明」。",
        )

    # ---------------- L04: Dividend Non-Guaranteed Disclosure (RED) ----------------
    m_div = _RE_L04_DIVIDEND.search(body)
    if m_div and not _RE_L04_NON_GUARANTEED.search(body):
        add(
            "L04_DIVIDEND_NON_GUARANTEED",
            "RED",
            m_div.group(0),
            m_div.start(),
            m_div.end(),
            "提及分红/红利/实现率，但全文缺失「非保证」合规提示。",
            "必须补充「分红属非保证利益，过往表现不代表未来回报」。",
        )

    # ---------------- L05: Asia Survey Denominator & Ex-Mainland (RED) ----------------
    m_china_mis = _RE_L05_CHINA_MISATTRIB.search(body)
    if m_china_mis:
        add(
            "L05_ASIA_DENOMINATOR",
            "RED",
            m_china_mis.group(0),
            m_china_mis.start(),
            m_china_mis.end(),
            "将永明亚洲六地调研（不含中国内地）误表述为中国/内地受访者数据。",
            "严禁归因为中国内地父母/家庭，须标明「覆盖亚洲六地，不含中国内地」及对应子组分母。",
        )
    else:
        m_asia = _RE_L05_ASIA_TRIGGER.search(body)
        if m_asia and not _RE_L05_EX_MAINLAND.search(body):
            add(
                "L05_ASIA_DENOMINATOR",
                "RED",
                m_asia.group(0),
                m_asia.start(),
                m_asia.end(),
                "引用永明亚洲调研数据但缺失「不含中国内地 / 亚洲六地」口径脚注。",
                "补充脚注「调研覆盖亚洲六地，不含中国内地」，并写清子组分母（52% = 有延续担忧子组；59% = 未启动规划子组）。",
            )

    # ---------------- L06: Eileen Gu Expired Rights & Non-Endorsement (RED) ----------------
    for m in _RE_L06_EILEEN.finditer(body):
        if _is_prohibition_meta_line(_line_at(body, m.start())):
            continue
        if _RE_L06_ENDORSE.search(body) or today > EILEEN_GU_EXPIRY_DATE:
            add(
                "L06_EILEEN_GU",
                "RED",
                m.group(0),
                m.start(),
                m.end(),
                "谷爱凌活动权益已于 2026-11-27 过期，且永久禁止暗示代言关系。",
                "立即移除谷爱凌姓名、素材及任何代言暗示。",
            )

    # ---------------- L07: Claim PII Triple & Turnaround Guarantee (RED) ----------------
    if _RE_L07_CLAIM_CTX.search(body):
        for pat in (_RE_L07_PII_1, _RE_L07_PII_2):
            for m in pat.finditer(body):
                add(
                    "L07_CLAIM_PII_TIMING",
                    "RED",
                    m.group(0),
                    m.start(),
                    m.end(),
                    "理赔案例包含可识别的「年龄+城市+职业/称谓」三要素 PII。",
                    "彻底脱敏处理，仅保留机制说明或高度抽象的匿名情景。",
                )
        for m in _RE_L07_TIMING.finditer(body):
            add(
                "L07_CLAIM_PII_TIMING",
                "RED",
                m.group(0),
                m.start(),
                m.end(),
                "理赔内容包含绝对获赔承诺或具体赔付时效承诺。",
                "删除时效或必然获赔表述，改为「实际理赔以保单条款及个案核赔结果为准」。",
            )

    # ---------------- L08: Brand Central Mechanics (YELLOW) ----------------
    for m in _RE_L08_SLOGAN_PUNCT.finditer(body):
        add(
            "L08_BRAND_MECHANICS",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "Brand Central 规范：英文口号「Making life brighter」末尾不可加标点。",
            "删除末尾标点，写为「Making life brighter」。",
        )
    for m in _RE_L08_LOWER_CLIENT.finditer(body):
        add(
            "L08_BRAND_MECHANICS",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "Brand Central 规范：英文文案中 Client / Clients 首字母须大写。",
            "将小写 client(s) 改为 Client(s)。",
        )
    for m in _RE_L08_SP_AA_MINUS.finditer(body):
        around = body[max(0, m.start() - 6) : min(len(body), m.end() + 14)]
        if _RE_L08_AA_UPGRADE.search(around):
            continue
        add(
            "L08_BRAND_MECHANICS",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "香港永明金融有限公司标普全球评级已于 2026 年 3 月由 AA- 上调至 AA，不应单独沿用旧评级 AA-。",
            "更新为「香港永明金融有限公司获标普全球评级 AA（展望稳定，2026 年 3 月由 AA- 上调）」。",
        )
    m_sp_aa = _RE_L08_SP_AA.search(body)
    if m_sp_aa and not _RE_L08_HK_ENTITY.search(body):
        add(
            "L08_BRAND_MECHANICS",
            "YELLOW",
            m_sp_aa.group(0),
            m_sp_aa.start(),
            m_sp_aa.end(),
            "引用标普全球评级 AA 时未明确具体评级主体（2026 年 3 月上调主体为香港永明金融有限公司）。",
            "标普 AA 评级主体须明确写到「香港永明金融有限公司（Sun Life Hong Kong Limited）」。",
        )
    if today < ANNIVERSARY_135_DATE:
        for m in _RE_L08_135_YEARS.finditer(body):
            add(
                "L08_BRAND_MECHANICS",
                "YELLOW",
                m.group(0),
                m.start(),
                m.end(),
                "入港 135 周年纪念日为 2027-02-22，在此之前不可写「逾 135 年」。",
                "改为「扎根香港逾 130 年（2027 年将迎来入港 135 周年）」。",
            )
    for m in _RE_L08_OLD_FONTS.finditer(body):
        add(
            "L08_BRAND_MECHANICS",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "Brand Central 2026-12 已停用旧字体 Agenda / Giovanni。",
            "统一改用 Noto Serif / Noto Sans（中文）与 Sunlife Sans。",
        )

    # ---------------- L09: Serious Context Emoji (YELLOW) ----------------
    if _RE_L09_SERIOUS_CTX.search(body):
        m_em = _RE_L09_EMOJI.search(body)
        if m_em:
            add(
                "L09_SERIOUS_EMOJI",
                "YELLOW",
                m_em.group(0),
                m_em.start(),
                m_em.end(),
                "理赔、身故、重疾、保单条款或致歉等严肃语境禁用 Emoji。",
                "移除所有表情符号，保持克制与专业语感。",
            )

    # ---------------- L10: Product Rate & Hard Push (YELLOW) ----------------
    for m in _RE_L10_PRODUCT_PUSH.finditer(body):
        add(
            "L10_PRODUCT_RATE_PUSH",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "出现具体收益演示、费率表或直推购买/私信领方案话术。",
            "收回到家庭规划框架与认知拆解层面，移除具体产品费率与推销引导。",
        )

    # ---------------- L11: Unverified Numbers (YELLOW) ----------------
    whitelist = set(DEFAULT_VERIFIED_NUMBERS)
    whitelist |= _extract_numbers(source_text)
    whitelist |= _extract_numbers(verified_kb_text)
    seen_unverified: set[str] = set()
    for m in _RE_L11_NUMBER.finditer(body):
        raw_num = m.group(0)
        norm_num = _normalize_number(raw_num)
        if norm_num in whitelist or norm_num in seen_unverified:
            continue
        trailing = body[m.end() : m.end() + 24]
        if "[待核]" in trailing or "待核" in trailing[:10]:
            continue
        seen_unverified.add(norm_num)
        add(
            "L11_UNVERIFIED_NUMBERS",
            "YELLOW",
            raw_num,
            m.start(),
            m.end(),
            f"数字「{raw_num}」未在已核实品牌事实库或本次输入材料中命中。",
            "请核对原始出处并补充来源脚注，或显式标注 [待核]。",
        )

    # ---------------- L12: Apology Guard (RED promo / YELLOW defensive) ----------------
    if _RE_L12_APOLOGY_CTX.search(body):
        for m in _RE_L12_PROMO.finditer(body):
            add(
                "L12_APOLOGY_PROMO",
                "RED",
                m.group(0),
                m.start(),
                m.end(),
                "致歉语境严禁夹带产品推荐、新品或优惠等营销信息。",
                "彻底移除促销与产品引导，仅保留真诚担责与后续处理说明。",
            )
        for m in _RE_L12_DEFENSIVE.finditer(body):
            add(
                "L12_APOLOGY_DEFENSIVE",
                "YELLOW",
                m.group(0),
                m.start(),
                m.end(),
                "致歉文案使用了防御性或推诿话术（如「系统原因」「sorry you feel」）。",
                "直接承认失误并给出明确改进/补偿动作，避免推给系统或客户感受。",
            )

    # ---------------- L13: Sensitive & Non-Inclusive English Terms ----------------
    for m in _RE_L13_RED.finditer(body):
        add(
            "L13_SENSITIVE_EN_TERMS",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "命中 Brand Central 英文敏感/禁忌表达。",
            "替换为「life claims」「died by suicide」「We offer our heartfelt condolences」。",
        )
    for m in _RE_L13_YELLOW.finditer(body):
        add(
            "L13_NON_INCLUSIVE_EN",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "命中 Brand Central 非包容性英文用词。",
            "替换为中性包容的现代英语表达（如 team / everyone / legacy / blocked）。",
        )

    # ---------------- L14: Brand Certainty Overclaim & Qualifier Drift (YELLOW) ----------------
    for m in _RE_L14_CERTAINTY.finditer(body):
        add(
            "L14_BRAND_CERTAINTY_OVERCLAIM",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "客户审稿反馈：避免用「确定性」修饰永明/百年名企/保单/分红收益。",
            "改写为「跨越百年的稳健与长期承诺」或「长期稳健规划框架」。",
        )
    for m in _RE_L14_APPROX_130.finditer(body):
        add(
            "L14_BRAND_CERTAINTY_OVERCLAIM",
            "YELLOW",
            m.group(0),
            m.start(),
            m.end(),
            "限定词漂移：已核实口径为「逾 130 年」，不宜弱化为「约 130 年」。",
            "修正为「逾 130 年」。",
        )

    # ---------------- L15: Group vs HK History Conflation (RED) ----------------
    for pat in (_RE_L15_HK_160, _RE_L15_GROUP_130):
        for m in pat.finditer(body):
            add(
                "L15_HISTORY_CONFLATION",
                "RED",
                m.group(0),
                m.start(),
                m.end(),
                "混淆了永明金融集团与香港永明的历史年份。",
                "严格区分：永明金融集团 1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；香港永明 1892 年扎根香港（逾 130 年，2027 年 135 周年）。",
            )

    # ---------------- L16: Fabricated First-Person Agent Voice (RED) ----------------
    for m in _RE_L16_AGENT_VOICE.finditer(body):
        add(
            "L16_FABRICATED_AGENT_VOICE",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "严禁以第一人称顾问/理赔人员口吻虚构经手客户或赔案故事。",
            "改为「永明专业团队观察」或客观机制拆解。",
        )

    # ---------------- L17: Report Data-Collection Optics & Attribution (YELLOW) ----------------
    m_coll = _RE_L17_COLLECT.search(body)
    if m_coll:
        add(
            "L17_DATA_COLLECTION_OPTICS",
            "YELLOW",
            m_coll.group(0),
            m_coll.start(),
            m_coll.end(),
            "避免暗示永明直接收集/采集用户个人数据，易引发隐私观感风险。",
            "清晰区分报告发布方与第三方调研执行方（如「由第三方研究机构开展匿名问卷调研」）。",
        )
    elif _RE_L17_JOINT_CTX.search(body):
        m_sole = _RE_L17_SOLE_REPORT.search(body)
        if m_sole and not _RE_L17_PARTNER_ATTR.search(body):
            add(
                "L17_DATA_COLLECTION_OPTICS",
                "YELLOW",
                m_sole.group(0),
                m_sole.start(),
                m_sole.end(),
                "提及第三方联合报告但未明确标注合作/调研执行方归属。",
                "补充「联合 XX 机构发布」并区分发布方、调研执行方与品牌案例。",
            )

    # ---------------- L18: Competitor Brand Mention (RED) ----------------
    for m in _RE_L18_COMPETITOR.finditer(body):
        if _is_prohibition_meta_line(_line_at(body, m.start())):
            continue
        add(
            "L18_COMPETITOR_MENTION",
            "RED",
            m.group(0),
            m.start(),
            m.end(),
            "小红书对外切口与成稿严禁点名提及或比较同业竞品品牌。",
            "删除同业品牌名称，改从高净值客户自身决策痛点与永明长期规划框架切入。",
        )

    red_count = sum(1 for f in findings if f.severity == "RED")
    yellow_count = sum(1 for f in findings if f.severity == "YELLOW")
    verdict: Verdict = "RED" if red_count > 0 else ("YELLOW" if yellow_count > 0 else "GREEN")
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)

    return LintReport(
        verdict=verdict,
        findings=tuple(findings),
        summary={
            "red_count": red_count,
            "yellow_count": yellow_count,
            "total_count": len(findings),
            "rule_ids": sorted({f.rule_id for f in findings}),
            "blocked": verdict == "RED",
        },
        elapsed_ms=elapsed_ms,
    )
