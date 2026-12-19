#!/usr/bin/env python3
"""Nightly decoupled SLHK denoising snapshotter & hash-idempotent Sun Life KB sync.

Runs independently after the 21:30 SLHK backfill (recommended launchd schedule: 21:45).
NEVER modifies `slhk_backfill.py` or `--source-dir`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Ensure sibling scripts/export_sunlife_kb.py is importable whether run as script or module.
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import export_sunlife_kb as kb_export  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SOURCE_DIR = Path("/Volumes/Elements/Work/Sun Life")
DEFAULT_SNAPSHOTS_PATH = Path("~/.local/state/insightbot-adaptive/slhk_daily_snapshots.jsonl")
DEFAULT_STATE_PATH = Path("~/.local/state/insightbot-adaptive/slhk_feedback_sync_state.json")
DEFAULT_OUTPUT_DIR = kb_export.DEFAULT_OUTPUT_DIR


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _load_posts_snapshot_payload(posts_json_path: Path, *, snap_date: str) -> dict[str, Any]:
    raw = json.loads(posts_json_path.read_text(encoding="utf-8"))
    raw_posts = raw.get("posts") or {}
    snap_posts: dict[str, dict[str, Any]] = {}
    iterable: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_posts, dict):
        iterable = [(str(k), v) for k, v in raw_posts.items() if isinstance(v, dict)]
    elif isinstance(raw_posts, list):
        iterable = [(str(v.get("id") or i), v) for i, v in enumerate(raw_posts) if isinstance(v, dict)]
    for key_id, item in iterable:
        pid = str(item.get("id") or key_id).strip()
        snap_posts[pid] = {
            "likes": int(item.get("likes") or 0),
            "collects": int(item.get("collects") or 0),
            "comments": int(item.get("comments") or 0),
            "shares": int(item.get("shares") or 0),
            "status": str(item.get("status") or "").strip(),
        }
    return {
        "date": snap_date,
        "updated_at": str(raw.get("updated_at") or dt.datetime.now(TZ).isoformat()),
        "posts": snap_posts,
    }


def upsert_daily_snapshot(
    snapshots_path: Path,
    posts_json_path: Path,
    *,
    snap_date: str | None = None,
) -> dict[str, Any]:
    """Append or replace today's idempotent snapshot row in `slhk_daily_snapshots.jsonl` (chmod 600)."""
    target = snapshots_path.expanduser()
    effective_date = snap_date or dt.datetime.now(TZ).date().isoformat()
    today_row = _load_posts_snapshot_payload(posts_json_path, snap_date=effective_date)

    rows: list[dict[str, Any]] = []
    if target.is_file():
        for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and str(obj.get("date") or "") != effective_date:
                rows.append(obj)
    rows.append(today_row)
    rows.sort(key=lambda r: str(r.get("date") or ""))
    # Keep rolling 120 days of daily snapshots
    rows = rows[-120:]

    serialized = "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows) + "\n"
    _atomic_write_text(target, serialized, mode=0o600)
    return {"date": effective_date, "total_days": len(rows), "post_count": len(today_row["posts"])}


def compute_source_fingerprint(source_dir: Path, snapshots_path: Path | None) -> str:
    """Compute combined SHA-256 across all relevant KB sources and detected spike IDs."""
    h = hashlib.sha256()

    candidates: list[Path] = [
        source_dir / kb_export.REL_POSTS_JSON,
        source_dir / kb_export.REL_COMPLIANCE_MD,
        source_dir / kb_export.REL_BRAND_FACTS_JSON,
        source_dir / kb_export.REL_CHECKLIST_JSON,
        source_dir / kb_export.REL_DESIGN_MD,
        source_dir / kb_export.REL_POCKET_CARD,
        source_dir / kb_export.REL_TRAINING_WORKSHOP,
        source_dir / kb_export.REL_DEMOS_5,
        source_dir / kb_export.REL_HNW_SYNTHESIS,
        source_dir / kb_export.REL_GOLDEN_POSTS_YAML,
    ]
    agent_sources_dir = source_dir / "08_RedNote/01_plan/agent_kb_sources"
    if agent_sources_dir.is_dir():
        for p in sorted(agent_sources_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in {".md", ".yaml", ".yml", ".json"}:
                if p not in candidates:
                    candidates.append(p)

    seen: set[Path] = set()
    for path in sorted(candidates, key=lambda x: str(x)):
        if path in seen:
            continue
        seen.add(path)
        rel = str(path.relative_to(source_dir)) if path.is_relative_to(source_dir) else str(path)
        h.update(rel.encode("utf-8"))
        if path.is_file():
            h.update(b":present:")
            h.update(hashlib.sha256(path.read_bytes()).digest())
        else:
            h.update(b":missing")

    spike_ids = sorted(kb_export.detect_daily_boost_spikes(snapshots_path))
    h.update(b"|spikes:")
    h.update(json.dumps(spike_ids, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()


def _load_sync_state(state_path: Path) -> dict[str, Any]:
    target = state_path.expanduser()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_sync_state(state_path: Path, state: dict[str, Any]) -> None:
    _atomic_write_text(
        state_path.expanduser(),
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
    )


def run_sync(
    *,
    source_dir: Path = DEFAULT_SOURCE_DIR,
    snapshots_path: Path = DEFAULT_SNAPSHOTS_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    dry_run: bool = False,
    force: bool = False,
    as_of_date: str | None = None,
    exporter_main=None,
) -> dict[str, Any]:
    """Run one nightly snapshot + hash-idempotent KB sync cycle."""
    now_iso = dt.datetime.now(TZ).isoformat()
    effective_date = as_of_date or dt.datetime.now(TZ).date().isoformat()
    resolved_src = source_dir.expanduser()
    posts_json_path = resolved_src / kb_export.REL_POSTS_JSON

    if not resolved_src.is_dir() or not posts_json_path.is_file():
        return {
            "status": "skipped_unavailable",
            "ts": now_iso,
            "reason": f"source unavailable: {posts_json_path}",
        }

    snap_info: dict[str, Any]
    if dry_run:
        snap_info = {"date": effective_date, "dry_run": True}
    else:
        snap_info = upsert_daily_snapshot(
            snapshots_path,
            posts_json_path,
            snap_date=effective_date,
        )

    fingerprint = compute_source_fingerprint(resolved_src, snapshots_path.expanduser())
    prev_state = _load_sync_state(state_path)
    if not force and prev_state.get("last_fingerprint") == fingerprint:
        return {
            "status": "unchanged",
            "ts": now_iso,
            "fingerprint": fingerprint[:12],
            "snapshot": snap_info,
        }

    argv = [
        "--source-dir",
        str(resolved_src),
        "--output-dir",
        str(output_dir.expanduser()),
        "--snapshots-path",
        str(snapshots_path.expanduser()),
        "--as-of-date",
        effective_date,
    ]
    if dry_run:
        argv.append("--dry-run")
    else:
        argv.append("--push")

    runner = exporter_main or kb_export.main
    rc = int(runner(argv) or 0)
    if rc != 0:
        return {
            "status": "failed",
            "ts": now_iso,
            "exit_code": rc,
            "fingerprint": fingerprint[:12],
            "snapshot": snap_info,
        }

    if not dry_run:
        _save_sync_state(
            state_path,
            {
                "last_fingerprint": fingerprint,
                "last_synced_at": now_iso,
                "last_date": effective_date,
                "snapshot": snap_info,
            },
        )

    return {
        "status": "dry_run_ok" if dry_run else "synced",
        "ts": now_iso,
        "fingerprint": fingerprint[:12],
        "snapshot": snap_info,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Nightly decoupled SLHK denoising snapshotter & hash-idempotent KB sync."
    )
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    parser.add_argument("--snapshots-path", type=Path, default=DEFAULT_SNAPSHOTS_PATH)
    parser.add_argument("--state-path", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--as-of-date", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = parse_args(argv)
    result = run_sync(
        source_dir=args.source_dir,
        snapshots_path=args.snapshots_path,
        state_path=args.state_path,
        output_dir=args.output_dir,
        dry_run=args.dry_run,
        force=args.force,
        as_of_date=args.as_of_date,
    )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["status"] in {"skipped_unavailable", "unchanged", "dry_run_ok", "synced"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
