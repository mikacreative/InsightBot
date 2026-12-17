"""Multi-slice Deep Sources Library (`deep_sources.json`) & on-demand cached podcast transcript mining.

Builds a reader-safe, multi-slice editorial library from two local knowledge assets:
1. Curated Book Pool (`<project_dir>/book_cards.yaml` — ALL books regardless of brief rotation state)
   converted deterministically into 2–4 distinct editorial slices per book (zero LLM cost).
2. Cached Full Podcast Transcripts (`~/.local/state/insightbot-adaptive/cache/podcast_transcripts/*.json`)
   extracted at most ONCE per episode into a sibling `chmod 600` `<eid>.slices.json` cache (3–5
   distinct evergreen HNW editorial slices, zero competitor-gossip/agency-meta angles).

Privacy & copyright contract:
- Raw verbatim transcripts stay strictly inside the local `chmod 600` cache directory.
- `exports/deep_sources.json` and `mine_cached_transcript()` NEVER output raw verbatim transcript dumps.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Callable

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

from . import _llm as dmx_llm
from .models import load_profile, now_cst_iso
from .podcast_transcript import (
    DEFAULT_CACHE_DIR,
    MAP_CHUNK_SIZE,
    MAP_CHUNK_THRESHOLD,
    _chunk_text,
)
from .synthesizer import classify_seed_eligibility

SCHEMA_VERSION = "1.0"
VALID_PILLARS = ("财富", "传承", "下一代", "健康")
VALID_COLUMNS = ("家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯")
_SAFE_EPISODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_PILLAR_DEFAULT_COLUMN: dict[str, str] = {
    "财富": "家业有明方",
    "传承": "家业有明方",
    "下一代": "时间有明迹",
    "健康": "思考有明见",
}

LLMCaller = Callable[..., Any]


def _resolve_cache_dir(cache_dir: Path | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env_dir = os.environ.get("PODCAST_TRANSCRIPT_CACHE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_CACHE_DIR


def _is_http_url(url: Any) -> bool:
    return str(url or "").strip().startswith(("http://", "https://"))


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path


def _validate_episode_id(episode_id: str) -> str:
    eid = str(episode_id or "").strip()
    if (
        not eid
        or ".." in eid
        or "/" in eid
        or "\\" in eid
        or "\x00" in eid
        or not _SAFE_EPISODE_ID_RE.match(eid)
    ):
        raise ValueError(f"Invalid episode_id: {episode_id!r}")
    return eid


def _safe_cache_file(cache_root: Path, filename: str) -> Path:
    root_resolved = cache_root.resolve()
    target = (root_resolved / filename).resolve()
    if target.parent != root_resolved:
        raise ValueError(f"Unsafe cache path resolved outside cache_dir: {filename!r}")
    return target


def _invoke_llm_json(
    llm_caller: LLMCaller | None,
    prompt: str,
    schema: dict[str, Any],
    *,
    schema_name: str,
    instructions: str,
    max_output_tokens: int = 3072,
    timeout: int = 120,
) -> dict[str, Any]:
    fn = llm_caller or dmx_llm.call_json
    res = fn(
        prompt,
        schema,
        schema_name=schema_name,
        instructions=instructions,
        web_search=False,
        reasoning_effort="low",
        max_output_tokens=max_output_tokens,
        timeout=timeout,
    )
    if isinstance(res, tuple) and len(res) >= 1:
        obj = res[0]
    else:
        obj = res
    if not isinstance(obj, dict):
        raise ValueError("LLM caller did not return a JSON object")
    return obj


# ---------------- 1. Book Pool Deterministic Slicing ----------------


def _load_book_cards(pdir: Path) -> list[dict[str, Any]]:
    path = pdir / "book_cards.yaml"
    if not path.is_file() or yaml is None:
        return []
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(loaded, dict):
        raw_list = loaded.get("books") or loaded.get("cards") or []
    elif isinstance(loaded, list):
        raw_list = loaded
    else:
        raw_list = []
    return [c for c in raw_list if isinstance(c, dict) and str(c.get("title") or "").strip()]


def _str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _book_to_deep_source(card: dict[str, Any], idx: int) -> dict[str, Any]:
    book_id = str(card.get("id") or f"book-{idx:02d}").strip()
    title = str(card.get("title") or "").strip()
    author = str(card.get("author") or "").strip()
    year = str(card.get("year") or "").strip()
    pillar = str(card.get("pillar") or "财富").strip()
    if pillar not in VALID_PILLARS:
        pillar = "财富"
    xhs_col = str(card.get("xhs_column") or card.get("xhs_column_hint") or _PILLAR_DEFAULT_COLUMN.get(pillar, "思考有明见")).strip()
    if xhs_col not in VALID_COLUMNS:
        xhs_col = _PILLAR_DEFAULT_COLUMN.get(pillar, "思考有明见")

    angle = str(card.get("counterintuitive_angle") or "").strip()
    insights = _str_list(card.get("core_insights")) + _str_list(card.get("key_points"))
    prompts = _str_list(card.get("xhs_angle_prompts")) + _str_list(card.get("xhs_angles"))
    questions = _str_list(card.get("applicable_questions"))
    watchout = str(card.get("compliance_note") or card.get("compliance_watchout") or "仅作理念探讨，不作收益或医疗承诺。").strip()

    # Deduplicate preserving order
    insights = list(dict.fromkeys(insights))
    prompts = list(dict.fromkeys(prompts))
    questions = list(dict.fromkeys(questions))

    slices: list[dict[str, Any]] = []

    def _add_slice(
        topic_title: str,
        core_insight: str,
        quotes: list[str],
        data_points: list[str],
        angle_hint: str,
    ) -> None:
        if len(slices) >= 4:
            return
        clean_title = topic_title.strip()[:40]
        clean_insight = core_insight.strip()
        if not clean_title or not clean_insight:
            return
        slices.append(
            {
                "slice_id": f"book:{book_id}:s{len(slices) + 1}",
                "topic_title": clean_title,
                "pillar": pillar,
                "xhs_column": xhs_col,
                "core_insight": clean_insight,
                "quotes": [q for q in quotes if q][:3],
                "data_points": [d for d in data_points if d][:3],
                "xhs_angle_hint": angle_hint.strip() or clean_title,
                "compliance_watchout": watchout,
            }
        )

    # Slice 1: Counterintuitive core thesis
    if angle:
        first_hint = prompts[0] if prompts else angle[:30]
        q1 = [f"《{title}》：{angle}"]
        dp1 = [insights[0]] if insights else []
        _add_slice(
            topic_title=first_hint[:36] if len(first_hint) <= 36 else f"{title}核心反常识视角",
            core_insight=angle,
            quotes=q1,
            data_points=dp1,
            angle_hint=first_hint,
        )

    # Slices 2..4: Distinct insights paired with xhs angle prompts / applicable questions
    for i, ins in enumerate(insights):
        if len(slices) >= 4:
            break
        if angle and i == 0 and len(insights) >= 3:
            # Keep insight[0] as standalone slice only if we still have room after pairing
            pass
        hint = prompts[i + 1] if (angle and i + 1 < len(prompts)) else (prompts[i] if i < len(prompts) else (questions[i] if i < len(questions) else ""))
        # Build crisp topic title from first clause of insight or paired prompt
        clause = re.split(r"[：:。；;]", ins, maxsplit=1)[0].strip()
        topic = hint[:36] if (hint and len(hint) <= 36) else (clause[:32] if len(clause) >= 6 else f"{title}洞见 {i + 1}")
        # Avoid repeating the exact same topic_title as Slice 1
        if any(s["topic_title"] == topic for s in slices):
            topic = clause[:32] if len(clause) >= 6 else f"{title}洞见 {i + 1}"
        _add_slice(
            topic_title=topic,
            core_insight=ins,
            quotes=[f"《{title}》（{author or '原著'}）：{ins}"],
            data_points=[questions[i]] if i < len(questions) else [],
            angle_hint=hint or ins[:36],
        )

    # Ensure at least 2 slices if a minimal book card only had angle + prompts/questions
    for extra in prompts + questions:
        if len(slices) >= 2:
            break
        if any(s["xhs_angle_hint"] == extra or s["core_insight"] == extra for s in slices):
            continue
        _add_slice(
            topic_title=extra[:36],
            core_insight=extra,
            quotes=[f"《{title}》：{extra}"],
            data_points=[],
            angle_hint=extra,
        )

    summary = angle or (insights[0] if insights else f"《{title}》常青书卡")
    return {
        "source_id": f"book:{book_id}",
        "kind": "book",
        "title": title,
        "author": author,
        "show_name": "",
        "year": year,
        "published_at": year,
        "url": str(card.get("url") or "").strip() if _is_http_url(card.get("url")) else "",
        "pillar": pillar,
        "xhs_column": xhs_col,
        "summary": summary[:220],
        "has_full_transcript": False,
        "episode_id": "",
        "slices": slices,
    }


# ---------------- 2. Cached Podcast Multi-Slice Extraction ----------------


PODCAST_SLICES_MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidate_topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic_title": {"type": "string"},
                    "pillar": {"type": "string", "enum": list(VALID_PILLARS)},
                    "core_insight": {"type": "string"},
                    "quotes": {"type": "array", "items": {"type": "string"}},
                    "data_points": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic_title", "pillar", "core_insight", "quotes", "data_points"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["candidate_topics"],
    "additionalProperties": False,
}

PODCAST_SLICES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "1-2句总结本期播客最值得高净值家庭关注的价值（不超过90字）。",
        },
        "slices": {
            "type": "array",
            "description": "提炼 3-5 个彼此独立、面向35-55岁高净值家庭的长青小红书内容切片（严禁包含竞品八卦、投流起号运营元讨论或未核实征税传闻）。",
            "items": {
                "type": "object",
                "properties": {
                    "topic_title": {"type": "string", "description": "切片主题名（不超过26字）。"},
                    "pillar": {"type": "string", "enum": list(VALID_PILLARS)},
                    "xhs_column": {"type": "string", "enum": list(VALID_COLUMNS)},
                    "core_insight": {"type": "string", "description": "核心洞见与家庭张力（不超过120字）。"},
                    "quotes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "1-3条带时间戳的精选简短原声引述（每条不超过70字，绝不粘贴长段逐字稿）。",
                    },
                    "data_points": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "节目中明确提及且可核查的数字或案例（无则留空数组，严禁编造）。",
                    },
                    "xhs_angle_hint": {"type": "string", "description": "1句面向高净值读者的小红书切口建议（不含竞品名，不超过32字）。"},
                    "compliance_watchout": {"type": "string", "description": "1句具体合规或口径提醒（不超过50字）。"},
                },
                "required": [
                    "topic_title",
                    "pillar",
                    "xhs_column",
                    "core_insight",
                    "quotes",
                    "data_points",
                    "xhs_angle_hint",
                    "compliance_watchout",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "slices"],
    "additionalProperties": False,
}


def _sanitize_podcast_slices(eid: str, raw_slices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in raw_slices:
        if not isinstance(item, dict):
            continue
        topic_title = str(item.get("topic_title") or "").strip()
        core_insight = str(item.get("core_insight") or "").strip()
        if not topic_title or not core_insight:
            continue
        xhs_angle_hint = str(item.get("xhs_angle_hint") or "").strip()
        # Deterministically filter out competitor-gossip / agency-meta / tax-rumor slices
        probe = {
            "headline": topic_title,
            "source_subject": "",
            "pillar": str(item.get("pillar") or ""),
            "content_seed": {"xhs_angle_title": xhs_angle_hint},
        }
        if classify_seed_eligibility(probe) == "strategy_only":
            continue

        pillar = str(item.get("pillar") or "财富").strip()
        if pillar not in VALID_PILLARS:
            pillar = "财富"
        xhs_col = str(item.get("xhs_column") or _PILLAR_DEFAULT_COLUMN.get(pillar, "思考有明见")).strip()
        if xhs_col not in VALID_COLUMNS:
            xhs_col = _PILLAR_DEFAULT_COLUMN.get(pillar, "思考有明见")

        quotes = [str(q).strip()[:120] for q in (item.get("quotes") or []) if str(q).strip()][:3]
        data_points = [str(d).strip()[:120] for d in (item.get("data_points") or []) if str(d).strip()][:4]
        cleaned.append(
            {
                "slice_id": f"podcast:{eid}:s{len(cleaned) + 1}",
                "topic_title": topic_title[:40],
                "pillar": pillar,
                "xhs_column": xhs_col,
                "core_insight": core_insight[:220],
                "quotes": quotes,
                "data_points": data_points,
                "xhs_angle_hint": (xhs_angle_hint or topic_title)[:60],
                "compliance_watchout": str(item.get("compliance_watchout") or "仅作观点探讨，不作收益或个案税务承诺。").strip()[:90],
            }
        )
        if len(cleaned) >= 5:
            break
    return cleaned


def _extract_podcast_slices_via_llm(
    ep_data: dict[str, Any],
    *,
    llm_caller: LLMCaller | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    eid = str(ep_data.get("eid") or "")
    show_name = str(ep_data.get("podcast_name") or "播客").strip()
    title = str(ep_data.get("title") or eid).strip()
    transcript = str(ep_data.get("transcript_text") or "").strip()

    instructions = (
        "你是高净值家庭生活与财富规划杂志主编，负责从长播客转写文本中拆解 3–5 个彼此独立、"
        "适合 35–55 岁高净值家庭阅读的长青内容切片。\n"
        "硬性规则：\n"
        "1. 严禁提取涉及同业保险竞品（友邦/AIA/保诚/Prudential/富卫/FWD/宏利/Manulife/安盛/AXA/万通/周大福）的八卦或对比；\n"
        "2. 严禁提取小红书运营/起号/投流元方法或未核实征税/查税传闻；\n"
        "3. 每条 quotes 只摘简短金句（≤70字），绝不粘贴大段逐字稿；严禁编造节目未提及的数据。"
    )

    if len(transcript) > MAP_CHUNK_THRESHOLD:
        chunks = _chunk_text(transcript, MAP_CHUNK_SIZE)
        mapped: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks, start=1):
            map_prompt = (
                f"节目：《{show_name}》— {title}（分段 {idx}/{len(chunks)}）\n"
                "请提炼本段中适合35-55岁高净值家庭（财富/传承/下一代/健康）的独立候选议题、简短时间戳金句和可核验数据：\n\n"
                f"{chunk}"
            )
            part = _invoke_llm_json(
                llm_caller,
                map_prompt,
                PODCAST_SLICES_MAP_SCHEMA,
                schema_name="deep_source_podcast_slices_map",
                instructions=instructions,
                max_output_tokens=2048,
                timeout=90,
            )
            mapped.append(part)
        reduce_prompt = (
            f"节目：《{show_name}》— {title}\n"
            "以下是分段提炼出的候选议题，请去重合并为 3–5 个彼此独立的高质感小红书内容切片：\n"
            f"{json.dumps(mapped, ensure_ascii=False, indent=2)}"
        )
    else:
        reduce_prompt = (
            f"节目：《{show_name}》— {title}\n"
            "请从以下播客全文中拆解 3–5 个彼此独立、面向35-55岁高净值家庭的长青小红书内容切片：\n\n"
            f"{transcript}"
        )

    out = _invoke_llm_json(
        llm_caller,
        reduce_prompt,
        PODCAST_SLICES_SCHEMA,
        schema_name="deep_source_podcast_slices",
        instructions=instructions,
        max_output_tokens=3072,
        timeout=120,
    )
    summary = str(out.get("summary") or "").strip()[:220]
    slices = _sanitize_podcast_slices(eid, list(out.get("slices") or []))
    return summary, slices


def _fallback_podcast_slices(ep_data: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Deterministic zero-LLM metadata fallback using cached digest (never raw transcript)."""
    eid = str(ep_data.get("eid") or "")
    show_name = str(ep_data.get("podcast_name") or "播客").strip()
    title = str(ep_data.get("title") or eid).strip()
    digest = ep_data.get("digest") if isinstance(ep_data.get("digest"), dict) else {}

    pillar = str(digest.get("pillar_fit") or "财富").strip()
    if pillar not in VALID_PILLARS:
        pillar = "财富"
    xhs_col = _PILLAR_DEFAULT_COLUMN.get(pillar, "思考有明见")

    theses = [str(x).strip() for x in (digest.get("core_theses") or []) if str(x).strip()]
    quotes_raw = [q for q in (digest.get("counterintuitive_quotes") or []) if isinstance(q, dict) and q.get("quote")]
    quotes = [
        (f"[{q.get('timestamp')}] " if q.get("timestamp") else "") + str(q.get("quote")).strip()[:80]
        for q in quotes_raw[:3]
    ]
    data_points = [str(x).strip() for x in (digest.get("verifiable_data_points") or []) if str(x).strip()][:3]

    slices: list[dict[str, Any]] = []
    if theses:
        for i, thesis in enumerate(theses[:3]):
            probe = {"headline": thesis, "source_subject": show_name, "pillar": pillar}
            if classify_seed_eligibility(probe) == "strategy_only":
                continue
            slices.append(
                {
                    "slice_id": f"podcast:{eid}:s{len(slices) + 1}",
                    "topic_title": thesis[:32],
                    "pillar": pillar,
                    "xhs_column": xhs_col,
                    "core_insight": thesis[:200],
                    "quotes": quotes[i : i + 1] if i < len(quotes) else quotes[:1],
                    "data_points": data_points[:2] if i == 0 else [],
                    "xhs_angle_hint": thesis[:40],
                    "compliance_watchout": "仅作播客观点参考，涉及具体数据请复核原出处。",
                }
            )
    if not slices:
        slices.append(
            {
                "slice_id": f"podcast:{eid}:s1",
                "topic_title": title[:36],
                "pillar": pillar,
                "xhs_column": xhs_col,
                "core_insight": f"来自《{show_name}》单集《{title}》，可在工作台按话题定向深挖全文。",
                "quotes": quotes[:2],
                "data_points": data_points[:2],
                "xhs_angle_hint": title[:40],
                "compliance_watchout": "仅作播客观点探讨，不作具体收益承诺。",
            }
        )
    summary = theses[0][:160] if theses else f"《{show_name}》· {title}"
    return summary, slices


def _podcast_cache_to_deep_source(
    ep_path: Path,
    *,
    cache_root: Path,
    allow_llm: bool,
    llm_caller: LLMCaller | None = None,
) -> dict[str, Any] | None:
    try:
        ep_data = json.loads(ep_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(ep_data, dict):
        return None

    raw_eid = str(ep_data.get("eid") or ep_path.stem).strip()
    try:
        eid = _validate_episode_id(raw_eid)
    except ValueError:
        return None
    title = str(ep_data.get("title") or "").strip()
    if not title:
        return None

    show_name = str(ep_data.get("podcast_name") or "播客").strip()
    published_at = str(ep_data.get("published_at") or "").strip()
    url = str(ep_data.get("url") or "").strip()
    has_transcript = bool(str(ep_data.get("transcript_text") or "").strip())

    slices_cache_path = _safe_cache_file(cache_root, f"{eid}.slices.json")
    summary = ""
    slices: list[dict[str, Any]] = []

    if slices_cache_path.is_file():
        try:
            cached_s = json.loads(slices_cache_path.read_text(encoding="utf-8"))
            if isinstance(cached_s, dict) and isinstance(cached_s.get("slices"), list) and cached_s["slices"]:
                summary = str(cached_s.get("summary") or "").strip()
                slices = _sanitize_podcast_slices(eid, cached_s["slices"])
        except Exception:
            slices = []

    if not slices and allow_llm and has_transcript:
        try:
            summary, slices = _extract_podcast_slices_via_llm(ep_data, llm_caller=llm_caller)
            if slices:
                _atomic_write_json(
                    slices_cache_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "eid": eid,
                        "title": title,
                        "podcast_name": show_name,
                        "extracted_at": now_cst_iso(),
                        "summary": summary,
                        "slices": slices,
                    },
                    mode=0o600,
                )
        except Exception:
            slices = []

    if not slices:
        summary, slices = _fallback_podcast_slices(ep_data)

    primary_pillar = slices[0]["pillar"] if slices else "财富"
    primary_col = slices[0]["xhs_column"] if slices else _PILLAR_DEFAULT_COLUMN.get(primary_pillar, "思考有明见")

    return {
        "source_id": f"podcast:{eid}",
        "kind": "podcast",
        "title": title,
        "author": show_name,
        "show_name": show_name,
        "year": published_at[:4] if len(published_at) >= 4 else "",
        "published_at": published_at,
        "url": url if _is_http_url(url) else "",
        "pillar": primary_pillar,
        "xhs_column": primary_col,
        "summary": summary or f"《{show_name}》· {title}",
        "has_full_transcript": has_transcript,
        "episode_id": eid,
        "slices": slices,
    }


def rebuild_deep_sources(
    pdir: Path,
    *,
    cache_dir: Path | None = None,
    allow_llm: bool = True,
    llm_caller: LLMCaller | None = None,
) -> Path:
    """Build and atomically write `<pdir>/exports/deep_sources.json` from Books + Cached Podcasts."""
    project_id = pdir.name
    try:
        profile = load_profile(pdir)
        project_id = str(profile.get("project_id") or pdir.name)
    except Exception:
        pass

    sources: list[dict[str, Any]] = []
    podcast_count = 0
    book_count = 0

    # 1. Cached full podcast transcripts (newest first by published_at)
    cache_root = _resolve_cache_dir(cache_dir)
    podcast_sources: list[dict[str, Any]] = []
    if cache_root.is_dir():
        for ep_path in sorted(cache_root.glob("*.json")):
            if ep_path.name.endswith(".slices.json") or ep_path.name.endswith(".tmp"):
                continue
            src = _podcast_cache_to_deep_source(
                ep_path,
                cache_root=cache_root,
                allow_llm=allow_llm,
                llm_caller=llm_caller,
            )
            if src is not None:
                podcast_sources.append(src)
    podcast_sources.sort(key=lambda s: (s.get("published_at") or "", s.get("episode_id") or ""), reverse=True)
    podcast_count = len(podcast_sources)
    sources.extend(podcast_sources)

    # 2. All curated book cards (regardless of rotation state)
    book_cards = _load_book_cards(pdir)
    for idx, card in enumerate(book_cards, start=1):
        sources.append(_book_to_deep_source(card, idx))
    book_count = len(book_cards)

    total_slices = sum(len(s.get("slices") or []) for s in sources)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": now_cst_iso(),
        "project_id": project_id,
        "counts": {
            "podcasts": podcast_count,
            "books": book_count,
            "total_slices": total_slices,
        },
        "sources": sources,
    }
    out_path = pdir / "exports" / "deep_sources.json"
    return _atomic_write_json(out_path, payload, mode=0o644)


# ---------------- 3. On-Demand Targeted Mining of Cached Podcast Transcript ----------------


MINE_CHUNK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "points": {"type": "array", "items": {"type": "string"}},
        "quotes": {"type": "array", "items": {"type": "string"}},
        "data_points": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["relevant", "points", "quotes", "data_points"],
    "additionalProperties": False,
}

MINE_FINAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found_relevant": {"type": "boolean"},
        "summary": {"type": "string", "description": "2-3句总结本期围绕该话题的核心回答（不超过140字）。"},
        "key_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3-5条结构化干货要点（严禁编造节目未提及的信息）。",
        },
        "quotes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-5条带时间戳的精选短原声引述（每条不超过80字，绝不粘贴整段逐字稿）。",
        },
        "data_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "节目中明确提及的相关数据或案例（无则留空数组）。",
        },
        "xhs_angle_ideas": {
            "type": "array",
            "items": {"type": "string"},
            "description": "1-2个可延展的小红书选题切口（严禁出现竞品名）。",
        },
        "compliance_watchout": {"type": "string", "description": "1句合规或口径提醒。"},
    },
    "required": [
        "found_relevant",
        "summary",
        "key_points",
        "quotes",
        "data_points",
        "xhs_angle_ideas",
        "compliance_watchout",
    ],
    "additionalProperties": False,
}


def mine_cached_transcript(
    episode_id: str,
    query: str,
    *,
    cache_dir: Path | None = None,
    llm_caller: LLMCaller | None = None,
) -> dict[str, Any]:
    """On-demand targeted mining against a local chmod-600 cached podcast transcript.

    - Strictly validates `episode_id` against path traversal.
    - Chunks transcripts >30k chars cleanly via Map-Reduce.
    - Never returns raw verbatim transcript dumps.
    """
    eid = _validate_episode_id(episode_id)
    clean_query = str(query or "").strip()
    if not clean_query:
        return {
            "ok": False,
            "episode_id": eid,
            "title": "",
            "show_name": "",
            "query": "",
            "extracted_markdown": "",
            "quotes_count": 0,
            "error": "请输入想深挖的话题或问题。",
        }

    cache_root = _resolve_cache_dir(cache_dir)
    ep_path = _safe_cache_file(cache_root, f"{eid}.json")
    if not ep_path.is_file():
        return {
            "ok": False,
            "episode_id": eid,
            "title": "",
            "show_name": "",
            "query": clean_query,
            "extracted_markdown": "",
            "quotes_count": 0,
            "error": f"未找到该期播客缓存：{eid}",
        }

    try:
        ep_data = json.loads(ep_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "episode_id": eid,
            "title": "",
            "show_name": "",
            "query": clean_query,
            "extracted_markdown": "",
            "quotes_count": 0,
            "error": f"读取缓存失败：{type(exc).__name__}",
        }

    title = str(ep_data.get("title") or eid).strip()
    show_name = str(ep_data.get("podcast_name") or "播客").strip()
    transcript = str(ep_data.get("transcript_text") or "").strip()
    if not transcript:
        return {
            "ok": False,
            "episode_id": eid,
            "title": title,
            "show_name": show_name,
            "query": clean_query,
            "extracted_markdown": "",
            "quotes_count": 0,
            "error": "该期播客暂无全文转写缓存。",
        }

    instructions = (
        "你是高净值金融与家庭生活方式内容研究编辑。请严格围绕用户提出的话题，从播客转写文本中定向提炼相关论点、"
        "简短带时间戳的原声金句和可核验案例/数据。\n"
        "铁律：绝不输出大段逐字稿；绝不编造节目中未提及的数字或观点；若节目未涉及该话题须如实说明；"
        "切口建议中严禁提及同业竞品品牌名。"
    )

    if len(transcript) > MAP_CHUNK_THRESHOLD:
        chunks = _chunk_text(transcript, MAP_CHUNK_SIZE)
        mapped: list[dict[str, Any]] = []
        for i, chunk in enumerate(chunks, start=1):
            map_prompt = (
                f"节目：《{show_name}》— {title}（分段 {i}/{len(chunks)}）\n"
                f"定向深挖话题：{clean_query}\n"
                "请提取本段与该话题直接相关的要点、简短时间戳原声和事实数据：\n\n"
                f"{chunk}"
            )
            part = _invoke_llm_json(
                llm_caller,
                map_prompt,
                MINE_CHUNK_SCHEMA,
                schema_name="deep_source_mine_chunk",
                instructions=instructions,
                max_output_tokens=1536,
                timeout=90,
            )
            if part.get("relevant") or part.get("points") or part.get("quotes"):
                mapped.append(part)
        reduce_prompt = (
            f"节目：《{show_name}》— {title}\n"
            f"定向深挖话题：{clean_query}\n"
            f"各分段提炼素材：\n{json.dumps(mapped, ensure_ascii=False, indent=2)}\n"
            "请整合输出面向编辑可直接送入选题创作的精炼结构化素材。"
        )
    else:
        reduce_prompt = (
            f"节目：《{show_name}》— {title}\n"
            f"定向深挖话题：{clean_query}\n"
            f"播客转写文本：\n\n{transcript}"
        )

    mined = _invoke_llm_json(
        llm_caller,
        reduce_prompt,
        MINE_FINAL_SCHEMA,
        schema_name="deep_source_mine_final",
        instructions=instructions,
        max_output_tokens=2048,
        timeout=120,
    )

    summary = str(mined.get("summary") or "").strip()
    points = [str(p).strip() for p in (mined.get("key_points") or []) if str(p).strip()][:5]
    quotes = [str(q).strip()[:120] for q in (mined.get("quotes") or []) if str(q).strip()][:5]
    data_points = [str(d).strip() for d in (mined.get("data_points") or []) if str(d).strip()][:4]
    ideas = [str(x).strip() for x in (mined.get("xhs_angle_ideas") or []) if str(x).strip()][:2]
    watchout = str(mined.get("compliance_watchout") or "").strip()

    md_lines = [
        f"### 《{show_name}》· {title}",
        f"**定向深挖话题**：{clean_query}",
        "",
    ]
    if summary:
        md_lines.extend([f"**核心提炼**：{summary}", ""])
    if points:
        md_lines.append("**关键论点**：")
        for p in points:
            md_lines.append(f"- {p}")
        md_lines.append("")
    if quotes:
        md_lines.append("**精选原声摘录**：")
        for q in quotes:
            md_lines.append(f"- {q}")
        md_lines.append("")
    if data_points:
        md_lines.append("**可核验数据/案例**：")
        for d in data_points:
            md_lines.append(f"- {d}")
        md_lines.append("")
    if ideas:
        md_lines.append("**可延展切口提示**：")
        for idea in ideas:
            md_lines.append(f"- {idea}")
        md_lines.append("")
    if watchout:
        md_lines.append(f"**口径提醒**：{watchout}")

    return {
        "ok": True,
        "episode_id": eid,
        "title": title,
        "show_name": show_name,
        "query": clean_query,
        "extracted_markdown": "\n".join(md_lines).strip(),
        "quotes_count": len(quotes),
    }
