"""Silent, privacy-preserving structured telemetry for Content Studio feedback loops.

Strict privacy guarantees:
- File mode is locked to `0o600`.
- NEVER stores full draft/caption/source bodies.
- Allowlists event types and truncates `instruction` to <= 120 chars.
- Recording errors are swallowed in caller helpers so telemetry never disrupts UI or API flows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any

DEFAULT_TELEMETRY_PATH = Path("~/.local/state/insightbot-content-studio/telemetry.jsonl")

ALLOWED_EVENTS = frozenset(
    {
        "seed_picked",
        "angle_chosen",
        "draft_refined",
        "seatbelt_triggered",
        "seatbelt_fixed",
        "copy_adopted",
        "deep_source_mined",
    }
)

CLIENT_ALLOWED_EVENTS = frozenset(
    {
        "seed_picked",
        "angle_chosen",
        "copy_adopted",
        "seatbelt_fixed",
    }
)

_CST = timezone(timedelta(hours=8))


def _now_cst_iso() -> str:
    return datetime.now(_CST).isoformat(timespec="seconds")


def _clean_short(val: Any, max_len: int) -> str:
    s = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    return s[:max_len]


def _clean_rule_ids(val: Any) -> list[str]:
    if not isinstance(val, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in val:
        rid = _clean_short(item, 48)
        if rid and rid not in out:
            out.append(rid)
        if len(out) >= 12:
            break
    return out


class TelemetryStore:
    """Append-only structured telemetry JSONL store (chmod 600)."""

    def __init__(self, path: Path | None = None) -> None:
        env_path = os.environ.get("CONTENT_STUDIO_TELEMETRY_PATH", "").strip()
        if path is not None:
            self.path = path.expanduser()
        elif env_path:
            self.path = Path(env_path).expanduser()
        else:
            self.path = DEFAULT_TELEMETRY_PATH.expanduser()
        self._lock = threading.Lock()

    def record(
        self,
        *,
        tenant_id: str,
        actor: str,
        event: str,
        column: str = "",
        content_type: str = "",
        source_id: str = "",
        source_kind: str = "",
        source_name: str = "",
        note_key: str = "",
        instruction: str = "",
        rule_ids: list[str] | tuple[str, ...] | None = None,
        copy_target: str = "",
        ts: str | None = None,
    ) -> dict[str, Any] | None:
        ev = _clean_short(event, 32).lower()
        if ev not in ALLOWED_EVENTS:
            return None

        entry: dict[str, Any] = {
            "ts": ts or _now_cst_iso(),
            "tenant_id": _clean_short(tenant_id, 48).lower(),
            "actor": _clean_short(actor, 128).lower(),
            "event": ev,
            "column": _clean_short(column, 32),
            "content_type": _clean_short(content_type, 32),
            "source_id": _clean_short(source_id, 96),
            "source_kind": _clean_short(source_kind, 24),
            "source_name": _clean_short(source_name, 80),
            "note_key": _clean_short(note_key, 96),
            "instruction": _clean_short(instruction, 120),
            "rule_ids": _clean_rule_ids(rule_ids),
            "copy_target": _clean_short(copy_target, 32),
        }

        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                str(self.path),
                os.O_APPEND | os.O_CREAT | os.O_WRONLY,
                0o600,
            )
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return entry

    def record_safe(self, **kwargs: Any) -> dict[str, Any] | None:
        """Best-effort record helper that never propagates exceptions."""
        try:
            return self.record(**kwargs)
        except Exception:
            return None

    def read_recent_events(
        self,
        *,
        days: int = 30,
        tenant_id: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        ref_now = now or datetime.now(_CST)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=_CST)
        cutoff = ref_now - timedelta(days=max(1, int(days)))
        target_tenant = (tenant_id or "").strip().lower()

        out: list[dict[str, Any]] = []
        for raw_line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if target_tenant and str(obj.get("tenant_id") or "").strip().lower() != target_tenant:
                continue
            ts_str = str(obj.get("ts") or "").strip()
            if ts_str:
                try:
                    ev_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    if ev_dt.tzinfo is None:
                        ev_dt = ev_dt.replace(tzinfo=_CST)
                    if ev_dt < cutoff:
                        continue
                except ValueError:
                    pass
            out.append(obj)
        return out
