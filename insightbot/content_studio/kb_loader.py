"""Knowledge Base selective router, seeds_latest.json loader, atomic in-UI claim, and external brief zip exporter."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
from typing import Any, Literal
import zipfile
from zoneinfo import ZoneInfo

from .tenants import TenantConfig

TZ = ZoneInfo("Asia/Shanghai")

# Patterns that MUST NEVER appear inside the sanitized external writer brief pack (.zip)
EXTERNAL_FORBIDDEN_NAMES_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:Annie|Tina|Tanya|Alice|Maggie|Roger|Joanna|Mel|Joyce|Eason|Mika|JC)(?![A-Za-z])|"
    r"(?:华生|佳佳|小明说金融|团圆姐姐))",
    re.I,
)
EXTERNAL_FORBIDDEN_PATHS_RE = re.compile(r"(?:/Users/(?:mikawang|[A-Za-z0-9._-]+)/|\.\./build/deck_shell\.html|内部审阅稿)")
EXTERNAL_FORBIDDEN_KPI_RE = re.compile(r"(?<!\d)195(?!\d)")

ANONYMIZED_7_QC_RULES_MD = """## 附：外部撰稿 7 条结构化质量校准清单（脱敏通用版）

1. **格式与载体模板一致**：图文严格遵循 3:4 卡片（单页信息克制、无大黄块与孤立黄圆点）；活动直击、快剪脚本、报告解读各自按对应结构落稿，不混写。
2. **官号视角与嘉宾身份清晰**：官方账号新闻稿严禁以“嘉宾出席”作为首句主新闻；导语必须先交代品牌主办、时间地点与核心发布，再清晰区分主办方、主持与受邀嘉宾角色。
3. **图文复盘与视频配文分工**：快剪/短视频配文只需 1 个强钩子引入观看，严禁把活动全貌或图文正文完整复述一遍。
4. **达人「换人检验」与真实场景**：多篇内容并置时避免重复铺垫背景；判断每篇切口是否绑定独特生活场景与真实决策视角，而非换谁都能念的通稿。
5. **稳健替代「确定性」**：不以“百年名企的确定性”或“分红确定性”作绝对化表述，统一改为“跨越百年的稳健与长期承诺”或长期规划框架。
6. **严格区分集团与香港历史及评级主体**：永明金融集团 1865 年创立于加拿大蒙特利尔（逾 160 年，现全球总部位于多伦多）；香港永明 1892 年扎根香港（逾 130 年，2027 年 2 月 22 日为入港 135 周年，此前不写“逾 135 年”）；引用 2026 年 3 月标普全球评级 AA 时须明确主体为「香港永明金融有限公司（Sun Life Hong Kong Limited）」。
7. **报告解读先立问题、明晰归属**：开篇先说明“为什么单一维度/常规视角不够看”再给数据；明确区分发布方、第三方调研执行方与品牌案例，避免暗示品牌直接收集用户隐私数据。
"""


def _now_cst_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any], *, chmod_600: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if chmod_600:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


def estimate_tokens(text: str) -> int:
    """Quick CJK-aware token estimate (~0.6 tok/CJK char + ~0.28 tok/ASCII char)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.65 + other * 0.28) + 1


# ---------------- KB Loading & Selective Routing ----------------


def get_kb_status(tenant: TenantConfig) -> dict[str, Any]:
    """Return safe, reader-facing KB availability summary (no raw server paths)."""
    kb_dir = tenant.kb_dir
    expected = list(tenant.kb_files)
    manifest: dict[str, Any] = {}
    manifest_path = kb_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except Exception:
            manifest = {}

    present: list[dict[str, Any]] = []
    missing: list[str] = []
    total_tokens = 0
    for fname in expected:
        fp = kb_dir / fname
        if fp.is_file():
            content = fp.read_text(encoding="utf-8", errors="replace")
            toks = estimate_tokens(content)
            total_tokens += toks
            present.append({"file": fname, "bytes": fp.stat().st_size, "est_tokens": toks})
        else:
            missing.append(fname)

    staged = len(present) > 0
    return {
        "staged": staged,
        "ready_count": len(present),
        "expected_count": len(expected),
        "total_est_tokens": total_tokens,
        "exported_at": str(manifest.get("exported_at") or ""),
        "files": present,
        "missing_files": missing,
        "warning": (
            ""
            if staged and not missing
            else (
                "知识库尚未同步到当前环境，系统将以通用合规基线与您提供的材料运行，事实与数字请务必核对 [待核]。"
                if not staged
                else f"知识库部分文件缺失（{', '.join(missing)}），请及时同步最新 KB。"
            )
        ),
    }


def _read_kb_file(tenant: TenantConfig, filename: str) -> str:
    fp = tenant.kb_dir / filename
    if not fp.is_file():
        return ""
    return fp.read_text(encoding="utf-8", errors="replace").strip()


def extract_column_demos(
    demos_md: str,
    column: str = "",
    *,
    max_chars: int = 3800,
    max_demos: int = 2,
) -> str:
    """Selectively extract 1-2 column-matched demo excerpts from 06_column_demos_sanitized.md."""
    if not demos_md:
        return ""
    sections = re.split(r"(?m)(?=^#{1,2}\s+)", demos_md)
    sections = [s.strip() for s in sections if s.strip()]
    if not sections:
        return demos_md[:max_chars]

    if column:
        matched = [s for s in sections if column in s]
        if matched:
            combined = "\n\n---\n\n".join(matched[: max(1, max_demos)])
            return combined[:max_chars]

    demo_like = [s for s in sections if re.search(r"(?:Demo|样稿|P1|封面)", s, re.I)]
    picked = demo_like[0] if demo_like else sections[0]
    return picked[:max_chars]


def _condense_brand_voice(voice_md: str, *, max_chars: int = 2400) -> str:
    """Trim 03_brand_voice.md to core voice rules & dual litmus tests (<= max_chars) for fast writing prompts."""
    text = (voice_md or "").strip()
    if not text or len(text) <= max_chars:
        return text
    # Drop long before/after examples appendix first if present
    cut = re.search(r"(?m)^#{1,2}\s*(?:改写示例|参考示例|Examples|Before\s*/\s*After)", text, re.I)
    if cut and cut.start() > 400:
        text = text[: cut.start()].strip()
    if len(text) <= max_chars:
        return text
    # Cut cleanly on paragraph boundary
    trimmed = text[:max_chars]
    last_nl = trimmed.rfind("\n")
    if last_nl > max_chars // 2:
        trimmed = trimmed[:last_nl]
    return trimmed.strip()


def format_posts_summary_compact(raw_json: str, *, max_items: int = 25) -> str:
    """Format 07_posts_published_summary.json into a compact dedup table for /angle."""
    if not raw_json:
        return ""
    try:
        data = json.loads(raw_json)
    except Exception:
        return ""
    posts = data.get("posts") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not isinstance(posts, list) or not posts:
        return ""
    lines = ["## 历史已发小红书笔记摘要（仅用于 /angle 防撞题核查）"]
    for item in posts[:max_items]:
        if not isinstance(item, dict):
            continue
        date = str(item.get("date") or "").strip()
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        tags = item.get("tags") or []
        tag_str = " ".join(f"#{str(t).lstrip('#')}" for t in tags[:4] if str(t).strip())
        lines.append(f"- {date} | {title}" + (f" ({tag_str})" if tag_str else ""))
    return "\n".join(lines)


def build_workflow_kb_context(
    tenant: TenantConfig,
    workflow: Literal["angle", "draft", "refine", "qc", "interview"],
    *,
    column: str = "",
) -> dict[str, Any]:
    """Selectively route KB files: lean ~4k-5k token writing prefix for speed + full KB for QC."""
    status = get_kb_status(tenant)
    chunks: list[str] = []
    loaded_files: list[str] = []
    verified_facts_text = ""

    if workflow == "qc":
        # Full QC rubric & reference pack for on-demand review mode
        for fname in (
            "01_brand_facts_verified.md",
            "02_compliance_redlines.md",
            "03_brand_voice.md",
            "04_editorial_positioning_5columns.md",
            "05_qc_rubric.md",
        ):
            content = _read_kb_file(tenant, fname)
            if content:
                chunks.append(f"<!-- KB:{fname} -->\n{content}")
                loaded_files.append(fname)
                if fname == "01_brand_facts_verified.md":
                    verified_facts_text = content
    else:
        # Stable lean writing prefix (~4k-5k tokens) for Bailian prefix caching & fast TTFT
        for fname in ("01_brand_facts_verified.md", "02_compliance_redlines.md"):
            content = _read_kb_file(tenant, fname)
            if content:
                chunks.append(f"<!-- KB:{fname} -->\n{content}")
                loaded_files.append(fname)
                if fname == "01_brand_facts_verified.md":
                    verified_facts_text = content

        voice_raw = _read_kb_file(tenant, "03_brand_voice.md")
        if voice_raw:
            condensed = _condense_brand_voice(voice_raw, max_chars=2400)
            if condensed:
                chunks.append(f"<!-- KB:03_brand_voice.md (lean) -->\n{condensed}")
                loaded_files.append("03_brand_voice.md")

        if workflow in ("draft", "refine"):
            demos_raw = _read_kb_file(tenant, "06_column_demos_sanitized.md")
            if demos_raw:
                excerpt = extract_column_demos(demos_raw, column=column, max_chars=1800, max_demos=1)
                if excerpt:
                    chunks.append(f"<!-- KB:06_column_demos_sanitized.md (matched:{column or 'default'}) -->\n{excerpt}")
                    loaded_files.append("06_column_demos_sanitized.md")

        if workflow == "angle":
            posts_raw = _read_kb_file(tenant, "07_posts_published_summary.json")
            compact_posts = format_posts_summary_compact(posts_raw, max_items=25)
            if compact_posts:
                chunks.append(compact_posts)
                loaded_files.append("07_posts_published_summary.json")
            perf_raw = _read_kb_file(tenant, "09_performance_signals.md")
            if perf_raw:
                perf_excerpt = perf_raw[:1600].strip()
                chunks.append(f"<!-- KB:09_performance_signals.md (topic-only, do not copy old style) -->\n{perf_excerpt}")
                loaded_files.append("09_performance_signals.md")

    context_text = "\n\n---\n\n".join(chunks)
    return {
        "context_text": context_text,
        "verified_facts_text": verified_facts_text,
        "loaded_files": loaded_files,
        "est_tokens": estimate_tokens(context_text),
        "staged": status["staged"],
        "warning": status["warning"],
    }


def resolve_studio_state_dir(tenant: TenantConfig, state_dir: Path | None = None) -> Path:
    """Resolve persistent per-tenant Content Studio state directory (outside KB staging)."""
    if state_dir is not None:
        return state_dir.expanduser() / "tenants" / tenant.tenant_id
    env_dir = os.environ.get("CONTENT_STUDIO_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser() / "tenants" / tenant.tenant_id
    return Path("~/.local/state/insightbot-content-studio").expanduser() / "tenants" / tenant.tenant_id


def load_learned_prefs(
    tenant: TenantConfig,
    *,
    state_dir: Path | None = None,
    max_chars: int = 700,
) -> str:
    """Load conservatively auto-learned editorial preferences if present (empty string otherwise)."""
    prefs_path = resolve_studio_state_dir(tenant, state_dir) / "learned_editorial_prefs.md"
    if not prefs_path.is_file():
        return ""
    try:
        text = prefs_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    return text[:max_chars].strip()


# ---------------- Seeds Loading & Atomic In-UI Claim ----------------


# Defensive fallback pattern for hiding competitor / agency-meta / tax-rumor seeds from Studio default feed
STRATEGY_ONLY_SEED_RE = re.compile(
    r"(?:友邦|保诚|富卫|宏利|安盛|万通|周大福|"
    r"(?<![A-Za-z])(?:AIA|Prudential|FWD|Manulife|AXA)(?![A-Za-z])|"
    r"笔记日均|内容为什么好做|投流|起号|小红书运营|内容运营方法|征税传闻|查税传闻)",
    re.I,
)


def is_strategy_only_seed(seed: dict[str, Any]) -> bool:
    """Return True if a seed is strategy/competitor reference only and not a publishable XHS topic."""
    elig = str(seed.get("seed_eligibility") or "").strip().lower()
    if elig == "strategy_only":
        return True
    if str(seed.get("pillar") or "").strip() == "竞品与监管":
        return True
    seed_sub = seed.get("content_seed") if isinstance(seed.get("content_seed"), dict) else {}
    probe = " ".join(
        [
            str(seed.get("headline") or ""),
            str(seed.get("source_subject") or ""),
            str(seed_sub.get("xhs_angle_title") or ""),
        ]
    )
    return bool(STRATEGY_ONLY_SEED_RE.search(probe))


def load_seeds(
    tenant: TenantConfig,
    *,
    pillar: str = "",
    xhs_column: str = "",
    claim_status: str = "",
    q: str = "",
    include_strategy: bool = False,
    claimed_by_user: str = "",
    claimed_by_display: str = "",
) -> dict[str, Any]:
    """Load seeds_latest.json with publishable-seed filtering, mine filter, and graceful empty fallback."""
    path = tenant.seeds_path
    if not path.is_file():
        return {
            "project_id": tenant.tenant_id,
            "updated_at": "",
            "generated_at": "",
            "archive_url": "",
            "available": False,
            "total": 0,
            "raw_total": 0,
            "strategy_hidden_count": 0,
            "seeds": [],
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "project_id": tenant.tenant_id,
            "updated_at": "",
            "generated_at": "",
            "archive_url": "",
            "available": False,
            "total": 0,
            "raw_total": 0,
            "strategy_hidden_count": 0,
            "seeds": [],
        }

    seeds_all = raw.get("seeds") if isinstance(raw, dict) else []
    if not isinstance(seeds_all, list):
        seeds_all = []

    p_filter = pillar.strip()
    c_filter = xhs_column.strip()
    cs_filter = claim_status.strip().lower()
    q_filter = q.strip().lower()
    my_identities: set[str] = set()
    for raw_id in (claimed_by_user, claimed_by_display):
        norm = (raw_id or "").strip().lower()
        if not norm:
            continue
        my_identities.add(norm)
        if "@" in norm:
            my_identities.add(norm.split("@", 1)[0])

    eligible_pool: list[dict[str, Any]] = []
    strategy_hidden_count = 0
    for s in seeds_all:
        if not isinstance(s, dict):
            continue
        if not include_strategy and is_strategy_only_seed(s):
            strategy_hidden_count += 1
            continue
        eligible_pool.append(s)

    filtered: list[dict[str, Any]] = []
    for s in eligible_pool:
        if p_filter and str(s.get("pillar") or "").strip() != p_filter:
            continue
        if c_filter and str(s.get("xhs_column") or "").strip() != c_filter:
            continue
        claim_obj = s.get("claim") if isinstance(s.get("claim"), dict) else {}
        status_val = str(claim_obj.get("status") or "unclaimed").strip().lower()
        if cs_filter == "claimed" and status_val != "claimed":
            continue
        if cs_filter == "unclaimed" and status_val == "claimed":
            continue
        if cs_filter == "mine":
            if status_val != "claimed" or not my_identities:
                continue
            claimer_vals: set[str] = set()
            for raw_c in (claim_obj.get("claimed_by"), claim_obj.get("claimed_by_user")):
                c_norm = str(raw_c or "").strip().lower()
                if not c_norm:
                    continue
                claimer_vals.add(c_norm)
                if "@" in c_norm:
                    claimer_vals.add(c_norm.split("@", 1)[0])
            if not (claimer_vals & my_identities):
                continue
        if q_filter:
            seed_sub = s.get("content_seed") if isinstance(s.get("content_seed"), dict) else {}
            haystack = " ".join(
                [
                    str(s.get("headline") or ""),
                    str(s.get("source_subject") or ""),
                    " ".join(str(x) for x in (s.get("what_happened") or [])),
                    str(s.get("highlight_mechanism") or ""),
                    str(seed_sub.get("xhs_angle_title") or ""),
                    str(s.get("pillar") or ""),
                    str(s.get("xhs_column") or ""),
                ]
            ).lower()
            if q_filter not in haystack:
                continue
        filtered.append(s)

    ts = str(raw.get("updated_at") or raw.get("generated_at") or "")
    return {
        "project_id": str(raw.get("project_id") or tenant.tenant_id),
        "updated_at": ts,
        "generated_at": ts,
        "archive_url": str(raw.get("archive_url") or ""),
        "available": True,
        "total": len(eligible_pool),
        "raw_total": len(seeds_all),
        "strategy_hidden_count": strategy_hidden_count,
        "filtered_total": len(filtered),
        "seeds": filtered,
    }


def claim_seed(
    tenant: TenantConfig,
    seed_id: str,
    *,
    action: Literal["claim", "unclaim"],
    actor: str,
    display_name: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Atomically claim or release a seed in both memory.json['seed_claims'] and exports/seeds_latest.json."""
    target_id = seed_id.strip()
    if not target_id:
        raise ValueError("seed_id cannot be empty")
    if action not in ("claim", "unclaim"):
        raise ValueError(f"Unsupported claim action: {action!r}")

    seeds_path = tenant.seeds_path
    if not seeds_path.is_file():
        raise KeyError(f"seeds_latest.json not found for tenant {tenant.tenant_id}")

    seeds_payload = json.loads(seeds_path.read_text(encoding="utf-8"))
    seeds_list = seeds_payload.get("seeds") if isinstance(seeds_payload, dict) else None
    if not isinstance(seeds_list, list):
        raise KeyError(f"Seed {target_id!r} not found")

    matched_seed: dict[str, Any] | None = None
    for item in seeds_list:
        if isinstance(item, dict) and str(item.get("seed_id") or "").strip() == target_id:
            matched_seed = item
            break
    if matched_seed is None:
        raise KeyError(f"Seed {target_id!r} not found")

    now = _now_cst_iso()
    who = (display_name or actor).strip()
    if action == "claim":
        claim_record = {
            "status": "claimed",
            "claimed_by": who,
            "claimed_at": now,
            "note": note.strip(),
        }
        memory_record = {
            **claim_record,
            "claimed_by_user": actor.strip(),
            "source": "content_studio",
        }
    else:
        claim_record = {
            "status": "unclaimed",
            "claimed_by": "",
            "claimed_at": "",
            "note": "",
        }
        memory_record = {
            **claim_record,
            "released_by": who,
            "released_by_user": actor.strip(),
            "released_at": now,
            "source": "content_studio",
        }

    # 1. Atomically update memory.json["seed_claims"] while preserving all other keys
    memory_path = tenant.project_state_dir / "memory.json"
    memory_data: dict[str, Any] = {}
    if memory_path.is_file():
        try:
            loaded = json.loads(memory_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                memory_data = loaded
        except Exception:
            memory_data = {}
    seed_claims = memory_data.get("seed_claims")
    if not isinstance(seed_claims, dict):
        seed_claims = {}
    seed_claims[target_id] = memory_record
    memory_data["seed_claims"] = seed_claims
    _atomic_write_json(memory_path, memory_data, chmod_600=True)

    # 2. Atomically update seed["claim"] in place inside exports/seeds_latest.json
    matched_seed["claim"] = claim_record
    _atomic_write_json(seeds_path, seeds_payload)

    return matched_seed


# ---------------- Deep Sources Library (Podcasts + Book Pool) ----------------


def load_deep_sources(
    tenant: TenantConfig,
    *,
    kind: str = "",
    q: str = "",
) -> dict[str, Any]:
    """Load exports/deep_sources.json (podcasts & curated books with editorial slices)."""
    path = tenant.project_state_dir / "exports" / "deep_sources.json"
    empty_payload = {
        "project_id": tenant.tenant_id,
        "updated_at": "",
        "available": False,
        "counts": {"podcasts": 0, "books": 0, "total_slices": 0},
        "sources": [],
    }
    if not path.is_file():
        return empty_payload
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return empty_payload
    if not isinstance(raw, dict):
        return empty_payload

    all_sources = raw.get("sources") if isinstance(raw.get("sources"), list) else []
    k_filter = kind.strip().lower()
    q_filter = q.strip().lower()

    filtered: list[dict[str, Any]] = []
    for src in all_sources:
        if not isinstance(src, dict):
            continue
        if k_filter in ("podcast", "book") and str(src.get("kind") or "").strip().lower() != k_filter:
            continue
        if q_filter:
            slices = src.get("slices") if isinstance(src.get("slices"), list) else []
            slice_blob = " ".join(
                " ".join(
                    [
                        str(sl.get("topic_title") or ""),
                        str(sl.get("core_insight") or ""),
                        str(sl.get("xhs_column") or ""),
                        str(sl.get("xhs_angle_hint") or ""),
                        " ".join(str(x) for x in (sl.get("quotes") or [])),
                        " ".join(str(x) for x in (sl.get("data_points") or [])),
                    ]
                )
                for sl in slices
                if isinstance(sl, dict)
            )
            haystack = " ".join(
                [
                    str(src.get("title") or ""),
                    str(src.get("author") or ""),
                    str(src.get("show_name") or ""),
                    str(src.get("summary") or ""),
                    str(src.get("pillar") or ""),
                    str(src.get("xhs_column") or ""),
                    slice_blob,
                ]
            ).lower()
            if q_filter not in haystack:
                continue
        filtered.append(src)

    counts_raw = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
    podcasts_cnt = int(counts_raw.get("podcasts", sum(1 for s in all_sources if isinstance(s, dict) and s.get("kind") == "podcast")))
    books_cnt = int(counts_raw.get("books", sum(1 for s in all_sources if isinstance(s, dict) and s.get("kind") == "book")))
    total_slices = int(
        counts_raw.get(
            "total_slices",
            sum(len(s.get("slices") or []) for s in all_sources if isinstance(s, dict)),
        )
    )
    return {
        "project_id": str(raw.get("project_id") or tenant.tenant_id),
        "updated_at": str(raw.get("updated_at") or ""),
        "available": True,
        "counts": {"podcasts": podcasts_cnt, "books": books_cnt, "total_slices": total_slices},
        "total": len(all_sources),
        "filtered_total": len(filtered),
        "sources": filtered,
    }


def find_deep_source(tenant: TenantConfig, source_id: str) -> dict[str, Any] | None:
    """Look up a single DeepSource by source_id inside exports/deep_sources.json."""
    target = (source_id or "").strip()
    if not target:
        return None
    data = load_deep_sources(tenant)
    for src in data.get("sources") or []:
        if isinstance(src, dict) and str(src.get("source_id") or "").strip() == target:
            return src
    return None


# ---------------- On-the-Fly Sanitized External Brief Zip ----------------


def sanitize_for_external_pack(filename: str, content: str) -> str:
    """Strip internal review-evidence sections, names, local paths, and KPI references."""
    text = content or ""
    if filename == "05_qc_rubric.md":
        # Remove marker-fenced or heading-fenced internal historical review-evidence calibration section
        text = re.sub(
            r"(?ms)<!--\s*INTERNAL_QC_CALIBRATION_START\s*-->.*?<!--\s*INTERNAL_QC_CALIBRATION_END\s*-->",
            "",
            text,
        )
        text = re.sub(
            r"(?ms)^##\s+内部历史审稿校准参考.*$",
            "",
            text,
        ).strip()
        text = (text + "\n\n" + ANONYMIZED_7_QC_RULES_MD).strip()

    # Strip any lines containing internal names, local paths, or internal 195-post KPI
    clean_lines: list[str] = []
    for line in text.splitlines():
        if EXTERNAL_FORBIDDEN_NAMES_RE.search(line):
            continue
        if EXTERNAL_FORBIDDEN_KPI_RE.search(line):
            continue
        cleaned = EXTERNAL_FORBIDDEN_PATHS_RE.sub("", line)
        clean_lines.append(cleaned)
    return "\n".join(clean_lines).strip() + "\n"


def _verify_external_clean(filename: str, text: str) -> None:
    """Fail-closed leak check before emitting external brief pack bytes."""
    for label, pattern in (
        ("internal/client/KOL name", EXTERNAL_FORBIDDEN_NAMES_RE),
        ("local workspace path", EXTERNAL_FORBIDDEN_PATHS_RE),
        ("internal KPI target", EXTERNAL_FORBIDDEN_KPI_RE),
    ):
        m = pattern.search(text)
        if m:
            raise ValueError(f"External pack leak check failed in {filename}: matched {label} ({m.group(0)!r})")


def build_external_brief_zip(tenant: TenantConfig) -> tuple[bytes, str]:
    """Generate an on-the-fly sanitized external brief .zip aligned with export_sunlife_kb.py whitelist.

    Emits strictly the whitelisted files (01..06, keeping canonical 05_qc_rubric.md anonymized) + manifest.json.
    """
    now = dt.datetime.now(TZ)
    today_str = now.strftime("%Y%m%d")
    zip_name = f"{tenant.tenant_id}_external_brief_pack_{today_str}.zip"

    target_files = tenant.external_pack_files or (
        "01_brand_facts_verified.md",
        "02_compliance_redlines.md",
        "03_brand_voice.md",
        "04_editorial_positioning_5columns.md",
        "05_qc_rubric.md",
        "06_column_demos_sanitized.md",
    )

    packed: dict[str, str] = {}
    for fname in target_files:
        raw = _read_kb_file(tenant, fname)
        if not raw:
            continue
        sanitized = sanitize_for_external_pack(fname, raw)
        _verify_external_clean(fname, sanitized)
        packed[fname] = sanitized

    if "05_qc_rubric.md" not in packed:
        qc_only = ANONYMIZED_7_QC_RULES_MD.strip() + "\n"
        _verify_external_clean("05_qc_rubric.md", qc_only)
        packed["05_qc_rubric.md"] = qc_only

    manifest_files: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    total_tokens = 0
    for fname, content in packed.items():
        raw_bytes = content.encode("utf-8")
        toks = estimate_tokens(content)
        total_bytes += len(raw_bytes)
        total_tokens += toks
        manifest_files[fname] = {
            "bytes": len(raw_bytes),
            "est_tokens": toks,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }

    manifest_payload = {
        "schema_version": "1.0",
        "pack_type": "external_anonymized",
        "tenant_id": tenant.tenant_id,
        "display_name": tenant.display_name,
        "publication_positioning": tenant.publication_positioning or "家庭财富刊物",
        "persona_name": tenant.persona_name or "专业克制的长期伙伴",
        "columns": list(tenant.columns),
        "exported_at": now.isoformat(timespec="seconds"),
        "usage_note": (
            "本包已去除所有内部讨论、审稿人名、项目排期与非公开信息，仅用于外部撰稿对齐口径与风格。"
            "所有品牌事实与数据须严格以 01_brand_facts_verified.md 及本次需求为准，未核实数字一律标注 [待核]。"
        ),
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "total_est_tokens": total_tokens,
        "files": manifest_files,
    }
    manifest_text = json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n"
    _verify_external_clean("manifest.json", manifest_text)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname, content in packed.items():
            zf.writestr(fname, content)
        zf.writestr("manifest.json", manifest_text)

    return buf.getvalue(), zip_name
