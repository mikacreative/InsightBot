"""4 Fixed Structured Editorial Workflows (/angle, /draft, /qc, /interview) for Content Studio."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.request

from insightbot.adaptive_brief._llm import (
    CHAT_ENDPOINT,
    LLMError,
    RETRYABLE_HTTP,
    _load_api_key,
)

from .kb_loader import build_workflow_kb_context, load_learned_prefs
from .linters import LintReport, get_linter
from .tenants import TenantConfig

WorkflowName = Literal["angle", "draft", "qc", "interview", "refine"]
LLMCaller = Callable[..., tuple[str, dict[str, Any]]]
StreamCaller = Callable[..., tuple[str, dict[str, Any]]]

DASHSCOPE_CHAT_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DASHSCOPE_CREDENTIAL_PATHS: tuple[Path, ...] = (
    Path.home() / ".config/automationhub/vendors.env",
    Path.home() / ".config/automationhub/dashscope.env",
)
DMX_FALLBACK_MODEL = "deepseek-v4.1-flash-1017"


def _load_dashscope_key() -> str | None:
    """Load DashScope API key from env or local chmod-600 vendors.env (returns None if unavailable)."""
    for env_var in ("CONTENT_STUDIO_DASHSCOPE_API_KEY", "DASHSCOPE_API_KEY"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val
    for path in DASHSCOPE_CREDENTIAL_PATHS:
        if not path.is_file():
            continue
        try:
            for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == "DASHSCOPE_API_KEY":
                    val = v.strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            continue
    return None


def _resolve_provider_targets(model: str) -> list[dict[str, Any]]:
    """Build ordered provider list: Aliyun Bailian direct (enable_thinking=False) -> DMXAPI fallback."""
    targets: list[dict[str, Any]] = []
    ds_key = _load_dashscope_key()
    if ds_key:
        targets.append(
            {
                "provider": "dashscope",
                "endpoint": DASHSCOPE_CHAT_ENDPOINT,
                "api_key": ds_key,
                "model": model or "deepseek-v4.1-flash-1214",
                "extra_body": {"enable_thinking": False},
            }
        )
    try:
        dmx_key = _load_api_key()
    except LLMError:
        dmx_key = ""
    if dmx_key:
        dmx_model = DMX_FALLBACK_MODEL if (model or "").startswith("deepseek-v4.1-flash-1214") else (model or DMX_FALLBACK_MODEL)
        targets.append(
            {
                "provider": "dmxapi",
                "endpoint": CHAT_ENDPOINT,
                "api_key": dmx_key,
                "model": dmx_model,
                "extra_body": {},
            }
        )
    if not targets:
        raise LLMError("No LLM API key configured (checked DASHSCOPE_API_KEY and DMXAPI_KEY)")
    return targets


@dataclass
class WorkflowResult:
    workflow: WorkflowName
    markdown: str
    lint: LintReport
    final_verdict: Literal["RED", "YELLOW", "GREEN"]
    model: str
    elapsed_s: float
    rewrite_attempted: bool = False
    initial_lint_verdict: str = ""
    kb_warning: str = ""
    loaded_kb_files: list[str] = field(default_factory=list)
    kb_est_tokens: int = 0
    angles: list[dict[str, Any]] = field(default_factory=list)
    revised_draft: str = ""
    note: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "workflow": self.workflow,
            "markdown": self.markdown,
            "lint": self.lint.to_dict(),
            "final_verdict": self.final_verdict,
            "model": self.model,
            "elapsed_s": self.elapsed_s,
            "rewrite_attempted": self.rewrite_attempted,
            "initial_lint_verdict": self.initial_lint_verdict,
            "kb_warning": self.kb_warning,
            "loaded_kb_files": list(self.loaded_kb_files),
            "kb_est_tokens": self.kb_est_tokens,
            "angles": list(self.angles),
            "revised_draft": self.revised_draft,
            "note": dict(self.note),
        }


def call_studio_llm(
    instructions: str,
    prompt: str,
    *,
    model: str = "deepseek-v4.1-flash-1214",
    max_output_tokens: int = 4096,
    temperature: float = 0.35,
    timeout: int = 120,
    retries: int = 2,
) -> tuple[str, dict[str, Any]]:
    """Call Aliyun Bailian direct (enable_thinking=False) with automatic DMXAPI fallback."""
    targets = _resolve_provider_targets(model)
    last_err: Exception | None = None

    for target in targets:
        body: dict[str, Any] = {
            "model": target["model"],
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": int(max_output_tokens),
            "temperature": temperature,
            **target["extra_body"],
        }
        headers = {
            "Authorization": f"Bearer {target['api_key']}",
            "Content-Type": "application/json",
            "User-Agent": "InsightBot-ContentStudio/0.2",
        }
        started = time.monotonic()
        for attempt in range(1, retries + 1):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(target["endpoint"], data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                choices = data.get("choices") or []
                if not choices:
                    raise LLMError(f"{target['provider']} returned empty choices")
                content = ((choices[0].get("message") or {}).get("content") or "").strip()
                if not content:
                    raise LLMError(f"{target['provider']} returned empty content")
                usage = data.get("usage") or {}
                meta = {
                    "provider": target["provider"],
                    "model": data.get("model") or target["model"],
                    "elapsed_s": round(time.monotonic() - started, 2),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                }
                return content, meta
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", errors="replace")[:320]
                last_err = LLMError(f"{target['provider']} HTTP {err.code}: {detail}")
                if err.code not in RETRYABLE_HTTP or attempt == retries:
                    break
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, LLMError) as err:
                last_err = err if isinstance(err, LLMError) else LLMError(f"{target['provider']} {type(err).__name__}: {err}")
                if attempt == retries:
                    break
            time.sleep(min(1.5 * attempt, 4.0))
    raise last_err or LLMError("Studio LLM call failed")


def stream_studio_llm(
    instructions: str,
    prompt: str,
    *,
    on_delta: Callable[[str], None] | None = None,
    model: str = "deepseek-v4.1-flash-1214",
    max_output_tokens: int = 4096,
    temperature: float = 0.35,
    timeout: int = 120,
) -> tuple[str, dict[str, Any]]:
    """True SSE streaming from Bailian direct (enable_thinking=False) with DMXAPI fallback."""
    targets = _resolve_provider_targets(model)
    last_err: Exception | None = None

    for target in targets:
        body: dict[str, Any] = {
            "model": target["model"],
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": int(max_output_tokens),
            "temperature": temperature,
            "stream": True,
            **target["extra_body"],
        }
        headers = {
            "Authorization": f"Bearer {target['api_key']}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "InsightBot-ContentStudio/0.2",
        }
        started = time.monotonic()
        ttft_s: float | None = None
        chunks: list[str] = []
        actual_model = target["model"]
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(target["endpoint"], data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if evt.get("model"):
                        actual_model = str(evt["model"])
                    choices = evt.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    # Explicitly read visible delta.content only (ignore reasoning_content)
                    piece = delta.get("content")
                    if piece:
                        if ttft_s is None:
                            ttft_s = round(time.monotonic() - started, 2)
                        chunks.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
            full_text = "".join(chunks).strip()
            if not full_text:
                raise LLMError(f"{target['provider']} stream returned empty content")
            return full_text, {
                "provider": target["provider"],
                "model": actual_model,
                "ttft_s": ttft_s,
                "elapsed_s": round(time.monotonic() - started, 2),
                "streamed": True,
            }
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")[:320]
            last_err = LLMError(f"{target['provider']} HTTP {err.code}: {detail}")
            if chunks:
                raise last_err from None
        except (urllib.error.URLError, TimeoutError, OSError, LLMError) as err:
            last_err = err if isinstance(err, LLMError) else LLMError(f"{target['provider']} {type(err).__name__}: {err}")
            if chunks:
                raise last_err from None
    raise last_err or LLMError("Studio LLM streaming failed")


# Backwards-compatible alias
call_dmx_markdown = call_studio_llm


def _build_shared_system_prompt(
    tenant: TenantConfig,
    kb_context: str,
    *,
    learned_prefs: str = "",
) -> str:
    cols = " | ".join(tenant.columns) if tenant.columns else "未限定"
    pillars = " | ".join(tenant.pillars) if tenant.pillars else "未限定"
    persona = tenant.persona_name or "清透的百年内行"
    positioning = tenant.publication_positioning or "一本家庭财富刊物"

    preamble = f"""你是 **{tenant.display_name}** 的小红书内容副主编。

### 账号定位与品牌人设（全局硬约束）
- 账号定位：**「{positioning}」**（严禁使用已停用旧词如“会客厅/旗舰店/时间博物馆/家有明方/岁月有铭记”）。
- 品牌人设：**「{persona}」**——理性乐观、平视交流、反焦虑、反催泪、反廉价网络梗、反保险说明书腔。
- 官方支柱：`{pillars}`
- 官方五栏目（严格 5 选 1）：`{cols}`

### 双重底线检验（所有输出必须同时通过）
1. **「去永明化检验」**：把文中“永明”遮掉换成任意友商，核心观点或支撑证据是否仍然成立？若依然成立则判不及格，必须绑定可核实的品牌积淀、硬核机制或专业视角（Claim + Hard Proof）。
2. **「内行检验」**：Plain Language 不等于降智浅薄——保留底层机制、结构性取舍与反常识判断，点到即止；既拒绝“公关空话”，也拒绝只剩免责声明的“防御性合规机器人”口吻。

### 零编造、纯文字聚焦与边界硬规则
- **纯文字聚焦原则**：本工作台只输出文字内容与信息结构，**严禁输出任何配色色号、版式风格、画面构想、字体建议、Logo 摆放位置或平面设计指导**（审美与视觉交由设计团队完成）。
- **严禁点名同业**：严禁在对外小红书切口或成稿中点名提及或比较同业竞品（友邦/保诚/富卫/宏利/安盛等）；一切观点必须从客户自身需求与永明长期框架出发。
- **零编造（Zero-Fabrication）**：所有品牌事实、年份、评级、AUM、调研数据必须严格来自下方知识库或用户本次输入；知识库未覆盖且用户未提供的新数字、案例或出处，一律显式标注 **`[待核]`**，严禁编造。
- **集团与香港历史及评级主体严格区分**：永明金融集团 1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；香港永明 1892 年扎根香港（逾 130 年，2027 年 2 月 22 日为入港 135 周年，此前严禁写“逾 135 年”）；引用标普全球评级 AA（2026 年 3 月由 AA- 上调，展望稳定）时，须明确主体为「香港永明金融有限公司（Sun Life Hong Kong Limited）」。
- **严禁泄露内部审稿记录**：知识库中如含内部历史审稿校准参考（`review-evidence`），仅供校准判断尺度，**严禁在任何输出中引用内部同事、客户对接人或具体 KOL 姓名、邮件日期或本地路径**。
- 输出使用简洁、可直接落地的中文 Markdown，不夹杂多余寒暄或过程自述。
"""
    parts = [preamble]
    if kb_context:
        parts.append(f"### 品牌与合规知识库上下文\n\n{kb_context}")
    prefs = (learned_prefs or "").strip()
    if prefs:
        parts.append(
            "### 团队近期编辑偏好（仅在满足品牌语感与 18 条红线前提下参考）\n\n" + prefs
        )
    return "\n\n---\n\n".join(parts)


def _draft_content_type_instructions(content_type: str, pages: int) -> str:
    ct = (content_type or "刊物图文").strip()
    structured_skeleton = f"""### 严格输出格式（必须逐节使用以下 Markdown 二级标题，零配色/版式/设计建议）
**上屏文字铁律**：每一页上屏文字**不需要、也不允许**出现任何栏目名称、封面、尾卡、编号小字（如「01 · xxx」）或顶部小字标签；每页只写干干净净的「主标」和「正文」！

## 备选标题
- （输出 3 条 ≤20 汉字标题，第 1 条为最推荐项）

## 逐页上屏文字
（默认按 {pages} 页组织，若信息密度适合 4–8 页可自然收口；每页严格使用 `### P1`、`### P2` ... 标题，每页下仅输出以下两行，严禁加入任何栏目名/封面/尾卡/顶部标签）
### P1
**主标**：<大字主标>
**正文**：<精简上屏正文，建议控制在 45–80 字以内，清透克制>

### P2
**主标**：<大字主标>
**正文**：<精简上屏正文>
（以此类推至末页）

## 小红书正文
（300–600 字，前两行直接抛真问题，零说教、零推销话术，结尾留克制互动问句）

## 话题标签
（4–6 枚，单行空格分隔，含官方栏目词 + `#SunLife永明` + 场景词）

## 合规与口径脚注
（1–2 句可直接置顶首评或文末复用的合规说明：明确出处、不含内地/子组分母、分红非保证、不构成产品推荐）

## 顾问私域转发参考
（1–2 句克制、非推销的微信转发破冰语）"""

    if ct == "活动首发直击":
        return f"""### 载体模板要求：`活动首发直击`（纯文字底稿，零视觉/配色/版式指导）
- **首发导语硬规则**：`## 小红书正文` 第一段**必须**写清何时、何地、谁主办、受邀嘉宾身份及核心发布内容；**严禁以“某嘉宾出席”作为首句主新闻**（可用一句金句作钩子，但紧接第二句必须澄清品牌主办与嘉宾受邀身份，严格区分主持与圆桌嘉宾）。

{structured_skeleton}"""
    if ct == "快剪脚本+配文":
        return """### 载体模板要求：`快剪脚本+配文`（纯文字脚本，不做美术指导）
1. **元信息**：所属栏目 · 目标读者 · 目标时长（30–60 秒）· 一句话核心主旨。
2. **## 备选标题**：3 条 ≤20 汉字标题。
3. **## 分段文字脚本**（Markdown 表格）：列严格为 `段落/时长 | 拍摄事件要点（仅写内容事实，不做美指） | 屏幕字幕/花字文案 | 候选同期声 SOT（须标 [随现场素材调整]）`。
4. **## 小红书正文**（≤180 字简短不重复配文）：仅用 1 个核心问题或反差钩子把读者引入视频，**严禁把活动全貌或脚本逐句复述一遍**。
5. **## 话题标签**（4–6 枚）+ **## 合规与口径脚注** + **## 顾问私域转发参考**（1–2 句）。"""
    if ct == "报告解读":
        return f"""### 载体模板要求：`报告解读`（纯文字底稿，零视觉/配色/版式指导）
- **立题开篇硬规则**：开篇必须先立**「为什么这个问题/维度本身成立」**（例如为什么单一指标/传统视角不够看），再呈现核心数据与分析框架。
- **归属清晰硬规则**：明确区分报告发布方、第三方调研执行方与品牌案例，**严禁暗示永明直接收集用户隐私数据**；若涉及永明亚洲调研（52%/59%/77%）须在正文与上屏文字双处注明「覆盖亚洲六地，不含中国内地」及子组分母。

{structured_skeleton}"""
    return f"""### 载体模板要求：`刊物图文`（纯文字底稿，零视觉/配色/版式指导）
{structured_skeleton}"""


def _detect_llm_qc_verdict(markdown: str) -> Literal["RED", "YELLOW", "GREEN"]:
    head = (markdown or "")[:600]
    if re.search(r"(?:🔴|\bRED\b|拦截，不可送审|阻断项)", head):
        return "RED"
    if re.search(r"(?:🟡|\bYELLOW\b|修订后可送审|修改后送审|待确认)", head):
        return "YELLOW"
    if re.search(r"(?:🟢|\bGREEN\b|可送审)", head):
        return "GREEN"
    return "YELLOW"


_ANGLE_HEADING_RE = re.compile(
    r"(?m)^(?:#{2,4}\s*|\*\*\s*)(?:切口|方案)\s*(\d+)\s*[：:.\-—]\s*(.+?)(?:\s*\*\*)?\s*$"
)
_ANGLE_STOP_RE = re.compile(r"(?m)^#{1,3}\s*(?:\d+[\.\、]\s*)?(?:历史撞题|防撞题|撞题核查)")


_ANGLE_FIELD_BOUNDARY = r"(?=\n\s*(?:[-*•]\s*)?\*\*[^*\n]{2,20}\*\*\s*[：:]|\n#{1,4}\s+|\Z)"


def _extract_angle_field(block: str, labels: str) -> str:
    """Extract a single-line or multi-line field value under any of ``labels`` inside an angle block."""
    pat = re.compile(
        rf"(?m)^\s*(?:[-*•]\s*)?\*{{0,2}}(?:{labels})\*{{0,2}}\s*[：:]\s*(.*?){_ANGLE_FIELD_BOUNDARY}",
        flags=re.S,
    )
    m = pat.search(block)
    if not m:
        return ""
    raw = m.group(1).strip()
    if not raw:
        return ""
    # Clean bold wrappers and normalize multi-line bullet continuations
    lines = []
    for ln in raw.splitlines():
        cleaned = re.sub(r"^\s*[-*•]\s*", "", ln).strip()
        cleaned = re.sub(r"^\*\*|\*\*$", "", cleaned).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def _parse_angles(markdown: str, valid_columns: tuple[str, ...] | list[str] = ()) -> list[dict[str, Any]]:
    """Deterministically parse individual angles (single-line or multi-line fields) from /angle Markdown."""
    text = (markdown or "").strip()
    if not text:
        return []
    matches = list(_ANGLE_HEADING_RE.finditer(text))
    if not matches:
        return []

    cols = [str(c).strip() for c in valid_columns if str(c).strip()]
    parsed: list[dict[str, Any]] = []
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        block = text[start:end]
        stop_m = _ANGLE_STOP_RE.search(block)
        if stop_m:
            block = block[: stop_m.start()]
        block = block.strip()
        title = re.sub(r"^\*\*|\*\*$", "", m.group(2).strip()).strip()
        chosen_col = ""
        col_line_m = re.search(r"(?:所属栏目|推荐栏目|栏目)\s*\*{0,2}\s*[：:]\s*([^\n]+)", block)
        if col_line_m:
            line_val = col_line_m.group(1)
            for c in cols:
                if c in line_val:
                    chosen_col = c
                    break
        if not chosen_col:
            for c in cols:
                if c in block:
                    chosen_col = c
                    break

        explanation = _extract_angle_field(
            block,
            r"切角说明|切角解释|核心思路|内容说明|35[–\-]55\s*岁高净值真实心理卡点|高净值真实心理卡点|心理卡点|切入点|受众痛点",
        )
        reason = _extract_angle_field(
            block,
            r"推荐理由|为什么推荐|差异化价值|「?去永明化检验」?(?:通过理由)?",
        )
        outline_raw = _extract_angle_field(
            block,
            r"内容推进骨架|6\s*页内容推进骨架|6\s*页图卡骨架|推进骨架|逐页骨架",
        )
        outline = " → ".join(ln for ln in outline_raw.splitlines() if ln) if "\n" in outline_raw else outline_raw

        titles_raw = _extract_angle_field(block, r"备选标题|3\s*个备选标题|参考标题")
        sample_titles: list[str] = []
        if titles_raw:
            parts = re.split(r"\n|\s+/\s+|｜|\|", titles_raw)
            for part in parts:
                t = re.sub(r"^\s*(?:\d+[\.\、\)]|[-*•])\s*", "", part).strip()
                t = re.sub(r"^【推荐】\s*|\s*【推荐】$", "", t).strip()
                t = t.strip("「」\"' ")
                if t:
                    sample_titles.append(t)

        # Fallback: if no explicit explanation label matched, extract first readable non-metadata lines
        if not explanation:
            fallback_lines: list[str] = []
            for ln in block.splitlines()[1:]:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                if re.match(r"^(?:[-*•]\s*)?\*{0,2}(?:所属栏目|推荐栏目|栏目|合规提醒|合规与口径)\*{0,2}\s*[：:]", s):
                    continue
                s = re.sub(r"^\s*[-*•]\s*", "", s)
                s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s).strip()
                if s:
                    fallback_lines.append(s)
                if len(fallback_lines) >= 2:
                    break
            explanation = " ".join(fallback_lines).strip()

        parsed.append(
            {
                "index": int(m.group(1)),
                "title": title,
                "column": chosen_col,
                "explanation": explanation,
                "reason": reason,
                "sample_titles": sample_titles[:5],
                "outline": outline,
                "hook": explanation,
                "body": block,
            }
        )
    return parsed


_NOTE_SECTION_RE = re.compile(r"(?m)^##\s+([^\n]+)$")
_NOTE_CARD_RE = re.compile(r"(?m)^###\s*(P\d{1,2})\b[^\n]*$", re.I)
_KICKER_LINE_RE = re.compile(r"(?m)^\s*(?:[-*]\s*)?\*{0,2}(?:顶部)?眉标\*{0,2}\s*[：:][^\n]*\n?")
_KICKER_PREFIX_RE = re.compile(
    r"^(?:(?:家业有明方|保障有明解|思考有明见|时间有明迹|新事有明讯)\s*[·•|｜:\-—]\s*)?"
    r"(?:封面|尾卡|0?\d\s*[·•])(?:\s*[：:·•\-—]\s*)?"
)


def _strip_kicker_prefix(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = _KICKER_PREFIX_RE.sub("", cleaned).strip()
    return cleaned


def _parse_note_structure(markdown: str) -> dict[str, Any]:
    """Deterministically parse a pure-text XHS note into structured titles, P1-PN cards, caption, tags, footnote, icebreaker.

    Returns {} gracefully for non-card formats (e.g. 快剪脚本+配文) or unparseable output so UI falls back cleanly.
    """
    text = (markdown or "").strip()
    if not text:
        return {}

    sec_matches = list(_NOTE_SECTION_RE.finditer(text))
    sections: dict[str, str] = {}
    for idx, m in enumerate(sec_matches):
        heading = m.group(1).strip()
        start = m.end()
        end = sec_matches[idx + 1].start() if idx + 1 < len(sec_matches) else len(text)
        body = text[start:end].strip()
        if "备选标题" in heading or "标题" == heading:
            sections["titles"] = body
        elif "逐页上屏文字" in heading or "上屏文字" in heading:
            sections["cards"] = body
        elif "小红书正文" in heading or "正文" == heading:
            sections["caption"] = body
        elif "话题标签" in heading or "标签" in heading:
            sections["tags"] = body
        elif "合规" in heading and "脚注" in heading:
            sections["footnote"] = body
        elif "私域" in heading or "转发" in heading:
            sections["icebreaker"] = body

    cards_raw = sections.get("cards", "")
    if not cards_raw:
        return {}

    card_matches = list(_NOTE_CARD_RE.finditer(cards_raw))
    if not card_matches:
        return {}

    cards: list[dict[str, str]] = []
    for idx, m in enumerate(card_matches):
        p_label = m.group(1).upper()
        start = m.end()
        end = card_matches[idx + 1].start() if idx + 1 < len(card_matches) else len(cards_raw)
        chunk = _KICKER_LINE_RE.sub("", cards_raw[start:end]).strip()
        if not chunk:
            continue

        h_m = re.search(
            r"(?:[-*]\s*)?\*{0,2}(?:主标|标题)\*{0,2}\s*[：:]\s*(.*?)(?=\n\s*(?:[-*]\s*)?\*{0,2}(?:正文|上屏正文|上屏文字|内容)\*{0,2}\s*[：:]|\Z)",
            chunk,
            flags=re.S,
        )
        b_m = re.search(
            r"(?:[-*]\s*)?\*{0,2}(?:正文|上屏正文|上屏文字|内容)\*{0,2}\s*[：:]\s*(.*)",
            chunk,
            flags=re.S,
        )
        if h_m:
            headline = _strip_kicker_prefix(h_m.group(1).strip())
            body = _strip_kicker_prefix(b_m.group(1).strip()) if b_m else ""
        else:
            lines = [ln.strip() for ln in chunk.splitlines() if ln.strip()]
            headline = _strip_kicker_prefix(lines[0]) if lines else ""
            body = _strip_kicker_prefix("\n".join(lines[1:])) if len(lines) > 1 else ""

        if headline or body:
            cards.append({"p": p_label, "headline": headline, "body": body})

    if not cards:
        return {}

    titles: list[str] = []
    for ln in sections.get("titles", "").splitlines():
        cleaned = re.sub(r"^\s*(?:[-*•]|\d+[\.\、\)])\s*", "", ln).strip()
        cleaned = re.sub(r"^【推荐】\s*|\s*【推荐】$", "", cleaned).strip()
        cleaned = re.sub(r"^\*\*|\*\*$", "", cleaned).strip()
        if cleaned and not cleaned.startswith("（"):
            titles.append(cleaned)

    return {
        "titles": titles[:5],
        "cards": cards,
        "caption": sections.get("caption", "").strip(),
        "tags": " ".join(sections.get("tags", "").split()),
        "footnote": sections.get("footnote", "").strip(),
        "icebreaker": sections.get("icebreaker", "").strip(),
    }


_REVISED_HEADING_RE = re.compile(
    r"(?m)^(?:#{1,4}\s*(?:\d+[\.\、]\s*)?|\*\*\s*)(?:一键)?合规修订版[^\n]*$"
)
_QC_FOOTER_RE = re.compile(r"(?m)^>\s*内部\s*QC\s*结论")


def _extract_revised_draft(markdown: str) -> str:
    """Extract clean revised copy under the '一键合规修订版' section from /qc output."""
    text = (markdown or "").strip()
    if not text:
        return ""
    m = _REVISED_HEADING_RE.search(text)
    if not m:
        return ""
    rest = text[m.end() :].lstrip("\r\n")
    cut_positions: list[int] = []
    next_heading = re.search(r"(?m)^#{1,2}\s+", rest)
    if next_heading:
        cut_positions.append(next_heading.start())
    footer_m = _QC_FOOTER_RE.search(rest)
    if footer_m:
        cut_positions.append(footer_m.start())
    if cut_positions:
        rest = rest[: min(cut_positions)]

    cleaned = rest.strip()
    cleaned = re.sub(r"^---+\s*$", "", cleaned, flags=re.M).strip()
    fence_m = re.match(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", cleaned, flags=re.S | re.I)
    if fence_m:
        cleaned = fence_m.group(1).strip()
    return cleaned


class WorkflowEngine:
    """Orchestrates the structured editorial workflows with streaming + invisible seatbelt linter."""

    def __init__(
        self,
        llm_caller: LLMCaller | None = None,
        stream_caller: StreamCaller | None = None,
    ) -> None:
        self._llm: LLMCaller = llm_caller or call_studio_llm
        if stream_caller is not None:
            self._stream_llm: StreamCaller = stream_caller
        elif llm_caller is not None:
            def _mock_stream(
                instructions: str,
                prompt: str,
                *,
                on_delta: Callable[[str], None] | None = None,
                **kwargs: Any,
            ) -> tuple[str, dict[str, Any]]:
                text, meta = llm_caller(instructions, prompt, **kwargs)
                if on_delta is not None and text:
                    step = max(24, len(text) // 4)
                    for i in range(0, len(text), step):
                        on_delta(text[i : i + step])
                return text, meta

            self._stream_llm = _mock_stream
        else:
            self._stream_llm = stream_studio_llm

    def _invoke(
        self,
        instructions: str,
        prompt: str,
        *,
        model: str,
        max_output_tokens: int,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if on_delta is not None:
            return self._stream_llm(
                instructions,
                prompt,
                on_delta=on_delta,
                model=model,
                max_output_tokens=max_output_tokens,
            )
        return self._llm(
            instructions,
            prompt,
            model=model,
            max_output_tokens=max_output_tokens,
        )

    def run_angle(
        self,
        tenant: TenantConfig,
        *,
        source_text: str,
        target_pillar: str = "",
        target_column: str = "",
        on_delta: Callable[[str], None] | None = None,
    ) -> WorkflowResult:
        if not source_text or not source_text.strip():
            raise ValueError("source_text 不能为空")
        started = time.monotonic()
        kb = build_workflow_kb_context(tenant, "angle")
        system_prompt = _build_shared_system_prompt(
            tenant, kb["context_text"], learned_prefs=load_learned_prefs(tenant)
        )

        user_prompt = f"""请执行 **`/angle`（硬料转译器）** 工作流，将下方素材转译为可直接拍板的小红书选题切口。

### 输入素材
- 目标支柱偏好：{target_pillar or '由你根据素材判断'}
- 目标栏目偏好：{target_column or '由你严格在官方 5 栏目中选择'}

```text
{source_text.strip()}
```

### 必选输出结构（Markdown）
1. **核心硬料提炼**：1–2 句提炼底层事实或反常识机制，并标注出处（素材未给出的数字严禁编造，标 `[待核]`）。
2. **1–4 个有本质差异的小红书切口方案**（按推荐度排序：**按素材厚度给出 1–4 个有本质差异的切口，薄料给 1–2 个扎实切口，厚料最多 4 个，绝不为凑数注水**）。每个切口**必须**严格使用如下标题与字段顺序（每项尽量单行紧凑，让编辑 5 秒读懂）：
   `### 切口 1：<简明切口名称>`（后续依次 `### 切口 2：...`）
   - **所属栏目**：严格 5 选 1（`{' | '.join(tenant.columns)}`）
   - **切角说明**：1–2 句大白话（严格 **≤55 汉字**），讲清这篇笔记写什么、从什么真实场景切入
   - **推荐理由**：仅写 **1 句精炼短句（严格 ≤40 汉字）**，点明打中 35–55 岁高净值什么痛点及永明讲得稳的理由（例：`切中 45+ 家庭最怕的资产混同盲区，永明百年视角讲规则不显推销`）
   - **备选标题**：2–3 个均 ≤20 汉字的备选标题，用 ` / ` 分隔
   - **内容推进骨架**：精简一行 `P1 ... → P2 ... → ... → P6 ...`（仅供进入成稿参考，严禁写视觉/配色建议）
   - **合规提醒**：1 句该切口必守的红线提示（如分红非保证 / 不含内地 / 不推产品 / 严禁点名同业）
3. **历史撞题核查**：使用 `## 历史撞题核查` 标题，对照知识库中的《历史已发小红书笔记摘要》，列出最相近的 0–2 篇历史已发帖标题与日期，并说明本次切口如何形成差异化。"""

        md, meta = self._invoke(
            system_prompt,
            user_prompt,
            model=tenant.default_model,
            max_output_tokens=3072,
            on_delta=on_delta,
        )
        linter = get_linter(tenant.linter_name)
        lint_report = linter(
            md,
            source_text=source_text,
            verified_kb_text=kb["verified_facts_text"],
        )
        parsed_angles = _parse_angles(md, tenant.columns)
        return WorkflowResult(
            workflow="angle",
            markdown=md,
            lint=lint_report,
            final_verdict=lint_report.verdict,
            model=str(meta.get("model") or tenant.default_model),
            elapsed_s=round(time.monotonic() - started, 2),
            kb_warning=kb["warning"],
            loaded_kb_files=kb["loaded_files"],
            kb_est_tokens=kb["est_tokens"],
            angles=parsed_angles,
            meta=meta,
        )

    def run_draft(
        self,
        tenant: TenantConfig,
        *,
        brief_text: str,
        column: str = "",
        content_type: str = "刊物图文",
        pages: int = 6,
        pillar: str = "",
        on_delta: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> WorkflowResult:
        if not brief_text or not brief_text.strip():
            raise ValueError("brief_text 不能为空")
        started = time.monotonic()
        chosen_col = column.strip() or (tenant.columns[0] if tenant.columns else "")
        chosen_type = content_type.strip() or "刊物图文"
        page_count = max(4, min(10, int(pages or 6)))

        kb = build_workflow_kb_context(tenant, "draft", column=chosen_col)
        system_prompt = _build_shared_system_prompt(
            tenant, kb["context_text"], learned_prefs=load_learned_prefs(tenant)
        )
        template_spec = _draft_content_type_instructions(chosen_type, page_count)

        user_prompt = f"""请执行 **`/draft`（刊物初稿生成器）** 工作流，基于下方切口/需求产出可直接进入审稿的成稿。

### 本次任务参数
- 指定栏目：`{chosen_col}`
- 载体形态：`{chosen_type}`
- 支柱偏好：{pillar or '按内容自动对齐'}
- 节奏原则：默认按 {page_count} 页纯文字推进组织（若内容适合 4–8 页，按信息密度自然收口，绝不把一句话拆两页凑数）

### 输入切口 / Brief
```text
{brief_text.strip()}
```

{template_spec}

### 写作铁律
- 严禁触发绝对化用语（第一/最大/最好/稳赚/零风险/保证收益）、旧定位词、谷爱凌权益、1892加拿大错误、集团/香港年份混淆、点名提及同业竞品或虚构第一人称顾问故事。
- 严禁输出配色色号、画面构想、版式风格、字体或 Logo 位置建议。
- 如提及分红/红利/实现率，必须写明「非保证」；如引用永明亚洲调研（52%/59%/77%），必须写明「不含中国内地」与子组分母。
- 知识库和 Brief 均未出现的数字一律标注 `[待核]`。"""

        md, meta = self._invoke(
            system_prompt,
            user_prompt,
            model=tenant.default_model,
            max_output_tokens=3584,
            on_delta=on_delta,
        )

        linter = get_linter(tenant.linter_name)
        initial_lint = linter(
            md,
            source_text=brief_text,
            verified_kb_text=kb["verified_facts_text"],
        )

        rewrite_attempted = False
        final_md = md
        final_lint = initial_lint

        # Invisible seatbelt: fast targeted surgical fix if ANY RED rule triggers
        if initial_lint.verdict == "RED":
            rewrite_attempted = True
            if on_status is not None:
                on_status("正在顺手修正几处合规表达…")
            red_items = "\n".join(
                f"- [{f.rule_id}] 命中 `{f.matched}`：{f.message} → 改法：{f.fix_hint}"
                for f in initial_lint.findings
                if f.severity == "RED"
            )
            rewrite_prompt = f"""请对下方成稿做**最小改动定点合规修复**：仅修改列出的 RED 违规句，**完整保留原有所有二级/三级标题、P1–PN 零小字结构与其余文字**，不要添加任何设计或配色建议。

### 必须定点修正的 RED 阻断项
{red_items}

### 原初稿
{md}

请直接输出修正后的完整成稿（不要解释修改过程）。"""

            rewritten_md, meta2 = self._llm(
                system_prompt,
                rewrite_prompt,
                model=tenant.default_model,
                max_output_tokens=3072,
            )
            if rewritten_md.strip():
                final_md = rewritten_md.strip()
                meta = {**meta, "rewrite_elapsed_s": meta2.get("elapsed_s")}
                final_lint = linter(
                    final_md,
                    source_text=brief_text,
                    verified_kb_text=kb["verified_facts_text"],
                )

        parsed_note = _parse_note_structure(final_md) if chosen_type != "快剪脚本+配文" else {}
        return WorkflowResult(
            workflow="draft",
            markdown=final_md,
            lint=final_lint,
            final_verdict=final_lint.verdict,
            model=str(meta.get("model") or tenant.default_model),
            elapsed_s=round(time.monotonic() - started, 2),
            rewrite_attempted=rewrite_attempted,
            initial_lint_verdict=initial_lint.verdict,
            kb_warning=kb["warning"],
            loaded_kb_files=kb["loaded_files"],
            kb_est_tokens=kb["est_tokens"],
            note=parsed_note,
            meta=meta,
        )

    def run_refine_draft(
        self,
        tenant: TenantConfig,
        *,
        current_draft: str,
        instruction: str,
        column: str = "",
        content_type: str = "刊物图文",
        source_context: str = "",
        on_delta: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> WorkflowResult:
        """Surgical single-pass draft refinement with pure-copy rules and invisible seatbelt fix."""
        if not current_draft or not current_draft.strip():
            raise ValueError("current_draft 不能为空")
        if not instruction or not instruction.strip():
            raise ValueError("instruction 不能为空")
        started = time.monotonic()
        chosen_col = column.strip() or (tenant.columns[0] if tenant.columns else "")
        chosen_type = content_type.strip() or "刊物图文"

        kb = build_workflow_kb_context(tenant, "refine", column=chosen_col)
        system_prompt = _build_shared_system_prompt(
            tenant, kb["context_text"], learned_prefs=load_learned_prefs(tenant)
        )
        ctx_block = (
            f"\n### 原始事实参考材料（用于保持事实一致，严禁编造新数字）\n```text\n{source_context.strip()}\n```\n"
            if source_context.strip()
            else ""
        )

        user_prompt = f"""请对下方成稿执行**局部精准微调**，只改编辑指定的地方，完整保留其余已经写好的结构、口径脚注与「清透的百年内行」语感。

### 本次微调参数
- 所属栏目：`{chosen_col}`
- 体裁：`{chosen_type}`
- 编辑微调指令：`{instruction.strip()}`
{ctx_block}
### 当前稿件
```markdown
{current_draft.strip()}
```

### 硬性约束
- 严格执行纯文字聚焦原则（严禁输出任何配色色号、版式风格、字体或 Logo 摆放建议）。
- **保持零小字结构化格式**：若原稿为图文笔记，必须完整保留 `## 备选标题`、`## 逐页上屏文字`（`### P1`..`### PN` 下仅保留 `**主标**` 与 `**正文**`，严禁添加任何栏目名称、封面、尾卡或顶部小字）、`## 小红书正文`、`## 话题标签`、`## 合规与口径脚注`、`## 顾问私域转发参考` 二级标题结构。
- 严禁点名提及同业竞品；严禁删掉必要的合规脚注（如分红非保证、不含中国内地口径、香港永明金融有限公司评级主体等）；未核实数字一律标 `[待核]`。
- 请直接输出微调后的完整纯文字成稿，不要解释修改过程。"""

        md, meta = self._invoke(
            system_prompt,
            user_prompt,
            model=tenant.default_model,
            max_output_tokens=3584,
            on_delta=on_delta,
        )

        linter = get_linter(tenant.linter_name)
        lint_source = "\n".join(x for x in (source_context, current_draft) if x)
        initial_lint = linter(
            md,
            source_text=lint_source,
            verified_kb_text=kb["verified_facts_text"],
        )

        rewrite_attempted = False
        final_md = md
        final_lint = initial_lint

        if initial_lint.verdict == "RED":
            rewrite_attempted = True
            if on_status is not None:
                on_status("正在顺手修正一处合规表达…")
            red_items = "\n".join(
                f"- [{f.rule_id}] 命中 `{f.matched}`：{f.message} → 改法：{f.fix_hint}"
                for f in initial_lint.findings
                if f.severity == "RED"
            )
            rewrite_prompt = f"""请对下方微调后的稿件做**最小改动定点合规修复**：仅修正列出的 RED 违规句，保留本次微调效果及原有 `##` / `### P1..PN` 零小字结构。

### 必须定点修正的 RED 阻断项
{red_items}

### 当前稿件
{md}

请直接输出修正后的完整成稿。"""
            rewritten_md, meta2 = self._llm(
                system_prompt,
                rewrite_prompt,
                model=tenant.default_model,
                max_output_tokens=3072,
            )
            if rewritten_md.strip():
                final_md = rewritten_md.strip()
                meta = {**meta, "rewrite_elapsed_s": meta2.get("elapsed_s")}
                final_lint = linter(
                    final_md,
                    source_text=lint_source,
                    verified_kb_text=kb["verified_facts_text"],
                )

        parsed_note = _parse_note_structure(final_md) if chosen_type != "快剪脚本+配文" else {}
        return WorkflowResult(
            workflow="refine",
            markdown=final_md,
            lint=final_lint,
            final_verdict=final_lint.verdict,
            model=str(meta.get("model") or tenant.default_model),
            elapsed_s=round(time.monotonic() - started, 2),
            rewrite_attempted=rewrite_attempted,
            initial_lint_verdict=initial_lint.verdict,
            kb_warning=kb["warning"],
            loaded_kb_files=kb["loaded_files"],
            kb_est_tokens=kb["est_tokens"],
            note=parsed_note,
            meta=meta,
        )

    def run_qc(
        self,
        tenant: TenantConfig,
        *,
        draft_text: str,
        review_gate: str = "成品送审",
        content_type: str = "刊物图文",
        source_context: str = "",
        on_delta: Callable[[str], None] | None = None,
    ) -> WorkflowResult:
        if not draft_text or not draft_text.strip():
            raise ValueError("draft_text 不能为空")
        started = time.monotonic()
        gate = review_gate.strip() or "成品送审"
        ct = content_type.strip() or "刊物图文"

        kb = build_workflow_kb_context(tenant, "qc")
        linter = get_linter(tenant.linter_name)

        # Stage 1: Deterministic 17-rule linter (LLM CANNOT downgrade RED!)
        stage1_lint = linter(
            draft_text,
            source_text=source_context,
            verified_kb_text=kb["verified_facts_text"],
        )

        system_prompt = _build_shared_system_prompt(tenant, kb["context_text"])
        stage1_md = stage1_lint.to_markdown()
        source_block = (
            f"\n### 参考背景 / 上一版稿件（用于事实核对与改稿回归检查）\n```text\n{source_context.strip()}\n```\n"
            if source_context.strip()
            else ""
        )

        lock_instruction = (
            "**强制锁定指令**：Stage 1 确定性规则引擎已命中 RED 阻断项，你的总评灯号**必须为 🔴 RED（修改后送审 · 阻断项）**，严禁降级为 YELLOW 或 GREEN！"
            if stage1_lint.verdict == "RED"
            else "请结合 Stage 1 结果与语义审核独立判断最终灯号（若存在隐蔽事实硬伤、角色错误、代言暗示或计划当已发生，同样须判 🔴 RED）。"
        )

        user_prompt = f"""请执行 **`/qc`（送审前品牌与合规预检）** 两阶段审核。

### 审稿元信息
- **审稿关口**：`{gate}`
- **载体形态**：`{ct}`
- **Stage 1 确定性规则引擎结果**：
{stage1_md}

{lock_instruction}

### 待审稿件
```text
{draft_text.strip()}
```
{source_block}

### 必选输出结构（严格对齐 `sunlife-social-content-qc` v0.2；**仅聚焦文字、事实、结构、语感与合规，不做平面设计或版式点评**）
1. **审稿头信息**：标明 `审稿关口` 与 `实际审阅素材范围`（如有缺失背景材料，写清缺哪份材料 / 哪方确认 / 须在哪一步前闭环）。
2. **总评灯号**：
   - 🔴 **RED（修改后送审 · 阻断项）** / 🟡 **YELLOW（修改后送审 / 待确认）** / 🟢 **GREEN（可送审）**
3. **四维打分（各 0–25，总分 100）**：
   - ① 去永明化检验（Claim + Hard Proof）
   - ② 点到即止与语感（避催泪煽情 / 廉价网络梗 / 保险说明书腔）
   - ③ 合规与事实口径（含严禁点名同业、集团/香港历史区分与评级主体准确）
   - ④ 35–55 岁高净值传播与私域转发抓手
4. **四项专项语义核查**：
   - 计划≠已发生 & 提纲≠原话（捕捉把未确认场景或谈资提纲写成现场原话的越界）
   - 多稿防重 & 达人「换人检验」（如含多篇/多载体素材，检查重复铺垫与视角是否可互换）
   - 可观察证据原则（**严禁**“不够 social / AI 味浓”等空泛评语，每条必须给出 `位置 + 可观察问题 + 依据 + 可直接替换写法`）
   - 改稿回归检查（尤其在 `改稿复核` 关口，检查修订是否误删主语、限定词 `逾/近/约`、出处或免责声明）
5. **逐条问题定位表**：`| 严重度 | 规则/维度 | 原文问题句 | 风险说明 | 可直接替换改法 |`
6. **事实与 `[待核]` 清单**：逐一核对文中所有数字、年份、评级与调研分母，未在知识库命中者标 `[待核]`。
7. **一键合规修订版**：当存在 RED 或 YELLOW 时，**必须使用 `## 一键合规修订版` 作为独立小节标题**，在其下输出可直接复制送审的最小改动干净成稿（不含修改说明）。
8. **固定尾注**（必须原样保留在末尾）：
   `> 内部 QC 结论，正式品牌、合规与权利审批由相应负责人确认。`"""

        md, meta = self._invoke(
            system_prompt,
            user_prompt,
            model=tenant.default_model,
            max_output_tokens=4096,
            on_delta=on_delta,
        )

        # Deterministic RED lock: LLM output can NEVER downgrade a Stage-1 RED verdict!
        llm_verdict = _detect_llm_qc_verdict(md)
        if stage1_lint.verdict == "RED":
            final_verdict: Literal["RED", "YELLOW", "GREEN"] = "RED"
            if llm_verdict != "RED":
                banner = (
                    f"> 🔴 **确定性红线锁红**：Stage 1 规则引擎已命中 `{stage1_lint.summary['red_count']}` 项 RED 阻断项"
                    f"（`{', '.join(f.rule_id for f in stage1_lint.findings if f.severity == 'RED')}`），"
                    "总评强制锁定为 **RED（拦截，不可送审）**，不可由模型降级放行。\n\n"
                )
                md = banner + md
        elif llm_verdict == "RED":
            final_verdict = "RED"
        elif stage1_lint.verdict == "YELLOW" or llm_verdict == "YELLOW":
            final_verdict = "YELLOW"
        else:
            final_verdict = "GREEN"

        revised_draft = _extract_revised_draft(md)
        return WorkflowResult(
            workflow="qc",
            markdown=md,
            lint=stage1_lint,
            final_verdict=final_verdict,
            model=str(meta.get("model") or tenant.default_model),
            elapsed_s=round(time.monotonic() - started, 2),
            kb_warning=kb["warning"],
            loaded_kb_files=kb["loaded_files"],
            kb_est_tokens=kb["est_tokens"],
            revised_draft=revised_draft,
            meta=meta,
        )

    def run_interview(
        self,
        tenant: TenantConfig,
        *,
        interviewee_role: str,
        topic: str,
        target_column: str = "",
        on_delta: Callable[[str], None] | None = None,
    ) -> WorkflowResult:
        if not topic or not topic.strip():
            raise ValueError("topic 不能为空")
        started = time.monotonic()
        role = interviewee_role.strip() or "精算师"
        kb = build_workflow_kb_context(tenant, "interview")
        system_prompt = _build_shared_system_prompt(tenant, kb["context_text"])

        user_prompt = f"""请执行 **`/interview`（专家 / 精算 / FSP 借脑提纲）** 工作流，为 15–30 分钟内部/专家轻访谈设计高信息密度问题。

### 访谈输入
- 受访者角色：`{role}`
- 访谈议题：`{topic.strip()}`
- 目标栏目：{target_column or '由你从官方 5 栏目中推荐'}

### 必选输出结构（Markdown）
1. **访谈目标与预期产出**：
   - 1 句说明这场 15–30 分钟采访要拿回的 1–2 篇小红书成稿方向。
   - 明确给出 **「永明专业团队观察」匿名署名建议**（说明如何借此显著降低个人出镜与法务审批成本）。
2. **5 个高质量反说明书访谈问题**（严禁“请介绍产品卖点/优势”类宣传册问法），每题必须包含以下 4 个字段：
   - **提问原文 (`question`)**：可直接发给客户/受访者的自然口语问法（聚焦认知误区、反常识取舍、生活类比或真实反差瞬间）
   - **设计意图 (`why_it_works`)**：这道题想挖出的反常识观点或可收藏框架
   - **防官话追问 (`follow_up`)**：1 句温和但精准的追问，防止对方背诵宣传册
   - **脱敏与合规边界 (`compliance_boundary`)**：采访与后续成稿时须提醒的避雷点（如理赔彻底匿名、不承诺时效、不比拼单年演示收益、分红非保证等）
3. **给客户的会前约采微信模板**：严格 **≤120 字**，礼貌、省时、可直接复制发给客户对接人约采。"""

        md, meta = self._invoke(
            system_prompt,
            user_prompt,
            model=tenant.default_model,
            max_output_tokens=3072,
            on_delta=on_delta,
        )
        linter = get_linter(tenant.linter_name)
        lint_report = linter(
            md,
            source_text=topic,
            verified_kb_text=kb["verified_facts_text"],
        )
        return WorkflowResult(
            workflow="interview",
            markdown=md,
            lint=lint_report,
            final_verdict=lint_report.verdict,
            model=str(meta.get("model") or tenant.default_model),
            elapsed_s=round(time.monotonic() - started, 2),
            kb_warning=kb["warning"],
            loaded_kb_files=kb["loaded_files"],
            kb_est_tokens=kb["est_tokens"],
            meta=meta,
        )
