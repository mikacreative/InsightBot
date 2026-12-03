"""Core data structures and 3-layer lightweight persistence (YAML Profile + JSON Memory)."""

from __future__ import annotations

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
