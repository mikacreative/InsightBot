"""Core data structures and 3-layer lightweight persistence (YAML Profile + JSON Memory)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
import datetime as dt
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    import yaml
except ImportError:  # pragma: no cover - optional for ad-hoc mode without YAML profiles
    yaml = None  # type: ignore[assignment]

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_STATE_ROOT = Path.home() / ".local/state/insightbot-adaptive/projects"


@dataclass
class TextFact:
    """Normalized textual evidence item from any pluggable connector."""

    fact_id: str
    connector: str  # web_search | justone_xhs | rss | manual
    source_name: str
    title: str
    content: str  # Full verified body / excerpt / comment thread (backend store)
    content_level: str  # full_body | comment_thread | web_article | search_snippet
    url: str
    published_at: str  # YYYY-MM-DD or "" if unknown
    query: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    comments: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MetricFact:
    """Deterministic structured table/series produced by code (never LLM-invented)."""

    metric_id: str
    connector: str
    title: str
    window: str
    methodology: str
    columns: list[str]
    rows: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConnectorStatus:
    connector: str
    status: str  # ok | partial | skipped | failed
    facts_count: int = 0
    metrics_count: int = 0
    api_calls: int = 0
    est_cost_rmb: float = 0.0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VisualSpec:
    """Grounded visual block rendered into both email (HTML/CSS) and read-only web page (SVG/HTML)."""

    kind: str  # bar_chart | comparison_matrix | timeline_steps
    title: str
    subtitle: str = ""
    unit: str = ""
    bars: list[dict[str, Any]] = field(default_factory=list)  # [{label, value, display, note}]
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    steps: list[dict[str, str]] = field(default_factory=list)  # [{stage, label, detail}]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Finding:
    finding_id: str
    source_subject: str  # Origin entity/trend (NOT "Client vs Competitor")
    headline: str
    claim_type: str  # trend | case | audience | opportunity | signal | insight
    what_happened: list[str]  # 2-3 crisp short bullets (source facts)
    highlight_mechanism: str  # Why it stands out / core mechanism
    brand_relevance: str  # Concrete implication for target brand
    boundary: str
    discussion_question: str
    fact_ids: list[str]
    source_takeaways: dict[str, str] = field(default_factory=dict)  # {fact_id: 1-line summary <=70 chars}
    visual: VisualSpec | None = None
    delta_note: str = ""
    # Backward-compatible convenience field for episodic summaries
    judgment: str = ""
    section: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


@dataclass
class BriefPackage:
    project_id: str
    display_name: str
    issue_id: str
    round_label: str
    generated_at: str
    window_label: str
    scope_line: str  # Clean 1-line human-readable observation scope (zero ops jargon)
    profile_rev: str  # Date-based backend traceability ID, e.g. 20261202-04 (never exposed to readers)
    adjustment_banner: str
    executive_summary: str
    delta_vs_previous: str
    findings: list[Finding]
    text_facts: list[TextFact]
    metric_facts: list[MetricFact]
    connector_statuses: list[ConnectorStatus]
    active_guidelines: list[dict[str, Any]]
    llm_meta: dict[str, Any] = field(default_factory=dict)
    evidence_url: str = ""
    evidence_token: str = ""
    edition: str = ""
    edition_title: str = ""

    def fact_map(self) -> dict[str, TextFact]:
        return {f.fact_id: f for f in self.text_facts}

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "display_name": self.display_name,
            "issue_id": self.issue_id,
            "round_label": self.round_label,
            "generated_at": self.generated_at,
            "window_label": self.window_label,
            "scope_line": self.scope_line,
            "profile_rev": self.profile_rev,
            "adjustment_banner": self.adjustment_banner,
            "executive_summary": self.executive_summary,
            "delta_vs_previous": self.delta_vs_previous,
            "findings": [f.to_dict() for f in self.findings],
            "text_facts": [f.to_dict() for f in self.text_facts],
            "metric_facts": [m.to_dict() for m in self.metric_facts],
            "connector_statuses": [c.to_dict() for c in self.connector_statuses],
            "active_guidelines": self.active_guidelines,
            "llm_meta": self.llm_meta,
            "evidence_url": self.evidence_url,
            "evidence_token": self.evidence_token,
            "edition": self.edition,
            "edition_title": self.edition_title,
        }


@dataclass
class EpisodicSlice:
    """Compact structured slice of a past issue (prevents Behavior Drift)."""

    issue_id: str
    round_label: str
    date: str
    profile_rev: str
    message_id: str
    subject: str
    evidence_url: str
    covered_topics: list[str]
    key_claims: list[str]
    cited_urls: list[str]
    metric_snapshot: dict[str, Any] = field(default_factory=dict)
    adjustment_applied: str = ""
    edition: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def now_cst_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec="seconds")


def today_yyyymmdd() -> str:
    return dt.datetime.now(TZ).strftime("%Y%m%d")


def current_profile_rev(profile: dict[str, Any]) -> str:
    """Return canonical date-based profile revision ID (YYYYMMDD-NN)."""
    raw = str(profile.get("profile_rev") or "").strip()
    if raw:
        return raw
    legacy_ver = int(profile.get("version") or 1)
    updated = str(profile.get("updated_at") or "")[:10].replace("-", "")
    day = updated if len(updated) == 8 and updated.isdigit() else today_yyyymmdd()
    return f"{day}-{legacy_ver:02d}"


def next_profile_rev(profile: dict[str, Any], day: str | None = None) -> str:
    """Compute next monotonic date-based revision ID: YYYYMMDD-01, YYYYMMDD-02, ..."""
    target_day = day or today_yyyymmdd()
    prev = current_profile_rev(profile)
    if prev.startswith(target_day + "-"):
        try:
            seq = int(prev.split("-", 1)[1]) + 1
            return f"{target_day}-{seq:02d}"
        except ValueError:
            pass
    return f"{target_day}-01"


def project_dir(project_id: str, root: Path | None = None) -> Path:
    base = root or DEFAULT_STATE_ROOT
    return base / project_id


def _require_yaml():
    if yaml is None:
        raise RuntimeError("PyYAML is required for YAML profile I/O (pip install pyyaml)")
    return yaml


def load_profile(pdir: Path) -> dict[str, Any]:
    path = pdir / "profile.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"Profile not found: {path}")
    data = _require_yaml().safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid profile YAML: {path}")
    return data


def save_profile(pdir: Path, profile: dict[str, Any], *, snapshot: bool = True) -> Path:
    pdir.mkdir(parents=True, exist_ok=True)
    rev = current_profile_rev(profile)
    profile["profile_rev"] = rev
    profile.pop("version", None)
    rendered = _require_yaml().safe_dump(profile, allow_unicode=True, sort_keys=False, width=110)
    path = pdir / "profile.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(rendered, encoding="utf-8")
    tmp.replace(path)
    if snapshot:
        rev_dir = pdir / "revisions"
        rev_dir.mkdir(parents=True, exist_ok=True)
        (rev_dir / f"{rev}.yaml").write_text(rendered, encoding="utf-8")
    return path


def load_memory(pdir: Path) -> dict[str, Any]:
    path = pdir / "memory.json"
    if not path.is_file():
        return {
            "episodes": [],
            "feedback_log": [],
            "team_suggestions": [],
            "pending_feedback": [],
            "pending_adjustment_banner": "",
            "processed_reply_ids": [],
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("episodes", [])
    data.setdefault("feedback_log", [])
    data.setdefault("team_suggestions", [])
    data.setdefault("pending_feedback", [])
    data.setdefault("pending_adjustment_banner", "")
    data.setdefault("processed_reply_ids", [])
    return data


def save_memory(pdir: Path, memory: dict[str, Any]) -> Path:
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / "memory.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(memory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def is_first_monday(day: dt.date) -> bool:
    """Return True when ``day`` is the first Monday of its calendar month."""
    return day.weekday() == 0 and 1 <= day.day <= 7


def parse_schedule_config(profile: dict[str, Any]) -> dict[str, Any]:
    """Normalize ``profile.schedule`` with safe defaults for zero-sudo Control Tower scheduling."""
    sched = profile.get("schedule") if isinstance(profile.get("schedule"), dict) else {}
    enabled = bool(sched.get("enabled", True))
    try:
        hour = max(0, min(23, int(sched.get("hour", 10))))
    except (TypeError, ValueError):
        hour = 10
    try:
        minute = max(0, min(59, int(sched.get("minute", 30))))
    except (TypeError, ValueError):
        minute = 30
    raw_days = sched.get("days_of_week")
    days: list[int] = []
    if isinstance(raw_days, list):
        for item in raw_days:
            try:
                val = int(item)
                if 0 <= val <= 6 and val not in days:
                    days.append(val)
            except (TypeError, ValueError):
                continue
        days.sort()
    return {
        "enabled": enabled,
        "hour": hour,
        "minute": minute,
        "days_of_week": days,
        "default_edition": str(sched.get("default_edition") or profile.get("default_edition") or "").strip(),
        "monthly_first_monday_edition": str(sched.get("monthly_first_monday_edition") or "").strip(),
    }


def is_schedule_due(
    profile: dict[str, Any],
    now: dt.datetime | None = None,
    *,
    catchup_minutes: int = 20,
) -> tuple[bool, str]:
    """Return ``(due, reason)`` for a project's normalized schedule in Asia/Shanghai time."""
    cur = (now.astimezone(TZ) if now and now.tzinfo else (now.replace(tzinfo=TZ) if now else dt.datetime.now(TZ)))
    cfg = parse_schedule_config(profile)
    if not cfg["enabled"]:
        return False, "disabled"
    if cfg["days_of_week"] and cur.weekday() not in cfg["days_of_week"]:
        return False, "weekday_mismatch"
    scheduled_dt = cur.replace(hour=cfg["hour"], minute=cfg["minute"], second=0, microsecond=0)
    delta_min = (cur - scheduled_dt).total_seconds() / 60.0
    if 0.0 <= delta_min <= float(max(1, catchup_minutes)):
        return True, f"due_window({cfg['hour']:02d}:{cfg['minute']:02d})"
    return False, ("before_window" if delta_min < 0 else "after_window")


def compute_next_run(
    profile: dict[str, Any],
    now: dt.datetime | None = None,
    *,
    already_ran_today: bool = False,
) -> str:
    """Compute human-readable next scheduled run timestamp in CST, or empty string if disabled."""
    cur = (now.astimezone(TZ) if now and now.tzinfo else (now.replace(tzinfo=TZ) if now else dt.datetime.now(TZ)))
    cfg = parse_schedule_config(profile)
    if not cfg["enabled"]:
        return ""
    for offset in range(0, 15):
        cand_date = cur.date() + dt.timedelta(days=offset)
        if offset == 0 and already_ran_today:
            continue
        if cfg["days_of_week"] and cand_date.weekday() not in cfg["days_of_week"]:
            continue
        cand_dt = dt.datetime(cand_date.year, cand_date.month, cand_date.day, cfg["hour"], cfg["minute"], tzinfo=TZ)
        if cand_dt <= cur:
            continue
        ed = select_scheduled_edition(profile, today=cand_date)
        suffix = f" ({ed})" if ed else ""
        return f"{cand_dt.strftime('%Y-%m-%d %H:%M')} CST{suffix}"
    return ""


def select_scheduled_edition(profile: dict[str, Any], today: dt.date | None = None) -> str:
    """Pick the active edition for ``today`` according to ``profile.schedule`` rules.

    Supported ``profile.schedule`` keys:
      - ``default_edition``: fallback edition (defaults to ``profile.default_edition`` or ``"daily"`` if defined).
      - ``monthly_first_monday_edition``: overrides default on the 1st Monday of each month.
      - ``monthly_day_overrides``: mapping ``{day_of_month: edition_name}``.
      - ``weekday_overrides``: mapping ``{weekday_0_mon_6_sun: edition_name}``.
    """
    day = today or dt.datetime.now(TZ).date()
    editions = profile.get("editions") if isinstance(profile.get("editions"), dict) else {}
    sched = profile.get("schedule") if isinstance(profile.get("schedule"), dict) else {}

    monthly_day_map = sched.get("monthly_day_overrides")
    if isinstance(monthly_day_map, dict):
        for k, v in monthly_day_map.items():
            try:
                if int(k) == day.day and str(v).strip():
                    return str(v).strip()
            except (TypeError, ValueError):
                continue

    first_mon_ed = str(sched.get("monthly_first_monday_edition") or "").strip()
    if first_mon_ed and is_first_monday(day):
        return first_mon_ed

    weekday_map = sched.get("weekday_overrides")
    if isinstance(weekday_map, dict):
        for k, v in weekday_map.items():
            try:
                if int(k) == day.weekday() and str(v).strip():
                    return str(v).strip()
            except (TypeError, ValueError):
                continue

    default_ed = str(sched.get("default_edition") or profile.get("default_edition") or "").strip()
    if default_ed:
        return default_ed
    if "daily" in editions:
        return "daily"
    return ""


def resolve_edition_profile(
    profile: dict[str, Any],
    edition: str | None = None,
    *,
    today: dt.date | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an in-memory effective profile copy and metadata for a named or ``auto`` edition.

    Never mutates the caller's profile dict or on-disk ``profile.yaml``.
    """
    eff = deepcopy(profile)
    editions = eff.get("editions") if isinstance(eff.get("editions"), dict) else {}
    requested = str(edition or "").strip()
    if requested.lower() == "auto":
        resolved = select_scheduled_edition(eff, today=today)
    elif requested:
        resolved = requested
    else:
        resolved = str(eff.get("default_edition") or "").strip()

    if not resolved:
        return eff, {"edition": "", "edition_title": "", "edition_focus": ""}

    if resolved not in editions or not isinstance(editions[resolved], dict):
        avail = ", ".join(sorted(editions.keys())) if editions else "(none)"
        raise ValueError(f"Unknown edition {resolved!r}; available editions: {avail}")

    ed_cfg = editions[resolved]

    # 1. Connector allowlist & per-connector overrides (strict isolation of paid sources)
    connectors_cfg = eff.setdefault("connectors", {})
    if "connectors_only" in ed_cfg and isinstance(ed_cfg["connectors_only"], list):
        allowed = {str(c).strip() for c in ed_cfg["connectors_only"] if str(c).strip()}
        for cname, cval in connectors_cfg.items():
            if isinstance(cval, dict):
                cval["enabled"] = cname in allowed
        for cname in allowed:
            if cname not in connectors_cfg:
                connectors_cfg[cname] = {"enabled": True}

    overrides = ed_cfg.get("connector_overrides")
    if isinstance(overrides, dict):
        for cname, patch_cfg in overrides.items():
            if not isinstance(patch_cfg, dict):
                continue
            cur = connectors_cfg.setdefault(cname, {})
            if isinstance(cur, dict):
                cur.update(patch_cfg)

    # 2. Collection mode / MCP overrides
    if ed_cfg.get("collection_mode"):
        eff.setdefault("collection", {})["mode"] = str(ed_cfg["collection_mode"]).strip().lower()
    if isinstance(ed_cfg.get("collection"), dict):
        col = eff.setdefault("collection", {})
        for k, v in ed_cfg["collection"].items():
            if k == "mcp" and isinstance(v, dict):
                col.setdefault("mcp", {}).update(v)
            else:
                col[k] = v

    # 3. Delivery overrides (subject_prefix, window_label, cc, etc.)
    delivery_cfg = eff.setdefault("delivery", {})
    for key in ("subject_prefix", "window_label", "publish_readonly_web", "recipient", "cc"):
        if key in ed_cfg and ed_cfg[key] is not None:
            delivery_cfg[key] = ed_cfg[key]
    if isinstance(ed_cfg.get("delivery"), dict):
        delivery_cfg.update(ed_cfg["delivery"])

    # 4. Procedural overrides (e.g. max_findings)
    if ed_cfg.get("max_findings") is not None:
        eff.setdefault("procedural", {})["max_findings"] = max(1, min(8, int(ed_cfg["max_findings"])))

    edition_title = str(
        ed_cfg.get("edition_title")
        or (ed_cfg.get("delivery") or {}).get("edition_title")
        or ""
    ).strip()
    edition_focus = str(ed_cfg.get("edition_focus") or "").strip()

    return eff, {
        "edition": resolved,
        "edition_title": edition_title,
        "edition_focus": edition_focus,
    }
