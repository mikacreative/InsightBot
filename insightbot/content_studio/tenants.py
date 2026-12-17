"""Config-driven multi-tenant registry for Content Studio."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_TENANTS_DIR = Path(__file__).resolve().parent / "tenants"
DEFAULT_MODEL = "deepseek-v4.1-flash-1017"


@dataclass(frozen=True)
class TenantConfig:
    tenant_id: str
    display_name: str
    subtitle: str
    kb_dir: Path
    seeds_path: Path
    project_state_dir: Path
    linter_name: str
    columns: tuple[str, ...] = field(default_factory=tuple)
    pillars: tuple[str, ...] = field(default_factory=tuple)
    default_model: str = DEFAULT_MODEL
    kb_files: tuple[str, ...] = field(default_factory=tuple)
    external_pack_files: tuple[str, ...] = field(default_factory=tuple)
    brand_accent: str = "#003946"
    brand_gold: str = "#EAB308"
    persona_name: str = ""
    publication_positioning: str = ""
    content_types: tuple[str, ...] = ("刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读")
    review_gates: tuple[str, ...] = ("方向送审", "达人分发", "成品送审", "改稿复核")
    interviewee_roles: tuple[str, ...] = ("精算师", "产品开发", "Hero Agent", "FSP 讲师/学员", "高管", "理赔服务团队")

    def to_public_dict(self) -> dict[str, Any]:
        """Client-facing tenant metadata (never exposes server filesystem paths)."""
        return {
            "tenant_id": self.tenant_id,
            "display_name": self.display_name,
            "subtitle": self.subtitle,
            "brand_accent": self.brand_accent,
            "brand_gold": self.brand_gold,
            "persona_name": self.persona_name,
            "publication_positioning": self.publication_positioning,
            "linter_name": self.linter_name,
            "columns": list(self.columns),
            "pillars": list(self.pillars),
            "content_types": list(self.content_types),
            "review_gates": list(self.review_gates),
            "interviewee_roles": list(self.interviewee_roles),
            "default_model": self.default_model,
        }


def _resolve_kb_dir(tenant_id: str, raw_kb_dir: str, kb_subdir: str | None) -> Path:
    env_kb_root = os.environ.get("CONTENT_STUDIO_KB_ROOT", "").strip()
    if env_kb_root:
        root = Path(env_kb_root).expanduser()
        candidates = []
        if kb_subdir:
            candidates.append(root / kb_subdir)
        candidates.append(root / f"{tenant_id}_agent_kb")
        candidates.append(root / tenant_id)
        for cand in candidates:
            if cand.is_dir():
                return cand
        # If root itself directly contains KB files (e.g. single-tenant local dev override), use root;
        # otherwise default to root/<kb_subdir or tenant_id> for clean multi-tenant isolation.
        if any((root / name).is_file() for name in ("manifest.json", "01_brand_facts_verified.md")):
            return root
        return root / (kb_subdir or f"{tenant_id}_agent_kb")
    return Path(raw_kb_dir).expanduser()


def _resolve_state_and_seeds(
    tenant_id: str,
    raw_state_dir: str,
    raw_seeds_path: str,
) -> tuple[Path, Path]:
    env_state_root = os.environ.get("CONTENT_STUDIO_STATE_ROOT", "").strip()
    if env_state_root:
        root = Path(env_state_root).expanduser()
        if (root / "projects" / tenant_id).exists() or (root / "projects").exists():
            state_dir = root / "projects" / tenant_id
        elif (root / tenant_id).exists():
            state_dir = root / tenant_id
        else:
            state_dir = root / "projects" / tenant_id
        seeds_path = state_dir / "exports" / "seeds_latest.json"
        return state_dir, seeds_path

    state_dir = Path(raw_state_dir).expanduser()
    seeds_path = Path(raw_seeds_path).expanduser() if raw_seeds_path else state_dir / "exports" / "seeds_latest.json"
    return state_dir, seeds_path


def _tuple_of_str(value: Any, fallback: tuple[str, ...] = ()) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return fallback
    items = tuple(str(x).strip() for x in value if str(x).strip())
    return items or fallback


def load_tenant_yaml(path: Path) -> TenantConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Tenant config must be a YAML mapping: {path}")

    tenant_id = str(raw.get("tenant_id") or path.parent.name).strip().lower()
    if not tenant_id:
        raise ValueError(f"Missing tenant_id in {path}")

    kb_dir = _resolve_kb_dir(
        tenant_id,
        str(raw.get("kb_dir") or f"/home/ubuntu/{tenant_id}_agent_kb"),
        str(raw.get("kb_subdir") or "").strip() or None,
    )
    state_dir, seeds_path = _resolve_state_and_seeds(
        tenant_id,
        str(raw.get("project_state_dir") or f"~/.local/state/insightbot-adaptive/projects/{tenant_id}"),
        str(raw.get("seeds_path") or ""),
    )

    return TenantConfig(
        tenant_id=tenant_id,
        display_name=str(raw.get("display_name") or tenant_id).strip(),
        subtitle=str(raw.get("subtitle") or "").strip(),
        kb_dir=kb_dir,
        seeds_path=seeds_path,
        project_state_dir=state_dir,
        linter_name=str(raw.get("linter_name") or "default").strip().lower(),
        columns=_tuple_of_str(raw.get("columns")),
        pillars=_tuple_of_str(raw.get("pillars")),
        default_model=str(raw.get("default_model") or os.environ.get("AUTOMATIONHUB_LLM_MODEL") or DEFAULT_MODEL).strip(),
        kb_files=_tuple_of_str(raw.get("kb_files")),
        external_pack_files=_tuple_of_str(raw.get("external_pack_files")),
        brand_accent=str(raw.get("brand_accent") or "#003946").strip(),
        brand_gold=str(raw.get("brand_gold") or "#EAB308").strip(),
        persona_name=str(raw.get("persona_name") or "").strip(),
        publication_positioning=str(raw.get("publication_positioning") or "").strip(),
        content_types=_tuple_of_str(
            raw.get("content_types"),
            ("刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"),
        ),
        review_gates=_tuple_of_str(
            raw.get("review_gates"),
            ("方向送审", "达人分发", "成品送审", "改稿复核"),
        ),
        interviewee_roles=_tuple_of_str(
            raw.get("interviewee_roles"),
            ("精算师", "产品开发", "Hero Agent", "FSP 讲师/学员", "高管", "理赔服务团队"),
        ),
    )


class TenantRegistry:
    """Loads and serves configured tenants from ``tenants/*/tenant.yaml``."""

    def __init__(self, tenants_dir: Path | None = None, *, tenants: dict[str, TenantConfig] | None = None) -> None:
        env_dir = os.environ.get("CONTENT_STUDIO_TENANTS_DIR", "").strip()
        self.tenants_dir = tenants_dir or (Path(env_dir).expanduser() if env_dir else DEFAULT_TENANTS_DIR)
        self._tenants: dict[str, TenantConfig] = {}
        if tenants is not None:
            for tid, cfg in tenants.items():
                self._tenants[tid.strip().lower()] = cfg
        else:
            self.reload()

    def reload(self) -> None:
        loaded: dict[str, TenantConfig] = {}
        if self.tenants_dir.is_dir():
            for yaml_path in sorted(self.tenants_dir.glob("*/tenant.yaml")):
                cfg = load_tenant_yaml(yaml_path)
                loaded[cfg.tenant_id] = cfg
        self._tenants = loaded

    def get(self, tenant_id: str) -> TenantConfig | None:
        if not tenant_id:
            return None
        return self._tenants.get(tenant_id.strip().lower())

    def tenant_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._tenants.keys()))
