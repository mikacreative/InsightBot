"""Production scheduled runner with flock concurrency guard, same-day idempotency, and owner-only alerts."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import sys
import traceback
from typing import Any
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from . import archive as brief_archive
from . import cli as brief_cli
from . import connectors as brief_connectors
from . import delivery as brief_delivery
from . import mcp_client as brief_mcp
from . import models as brief_models

TZ = ZoneInfo("Asia/Shanghai")


def _now_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec="seconds")


def _write_json_600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _notify_owner_pending_feedback(
    pdir: Path,
    *,
    display_name: str,
    owner_email: str,
    poll_summary: dict[str, Any],
) -> bool:
    """If team members or external senders replied, alert ONLY the owner so suggestions are never missed."""
    results = poll_summary.get("results") or []
    notable = [
        r
        for r in results
        if isinstance(r, dict)
        and r.get("status") in ("queued_team_suggestion", "quarantined_untrusted_sender")
    ]
    if not notable:
        return False

    memory = brief_models.load_memory(pdir)
    team_q = memory.get("team_suggestions") or []
    ext_q = memory.get("pending_feedback") or []

    lines = [
        f"{display_name} 简报收到 {len(notable)} 条待审反馈：",
        "",
        "按三层反馈策略，非主理人回复未直接改动 profile.yaml，已进入待审队列：",
        "",
    ]
    for item in notable:
        sender = item.get("sender") or "unknown"
        status = item.get("status")
        tag = "内部同事建议" if status == "queued_team_suggestion" else "外部发件人隔离"
        pool = team_q if status == "queued_team_suggestion" else ext_q
        snippet = ""
        for entry in reversed(pool):
            if str(entry.get("sender") or "").lower() == str(sender).lower():
                snippet = str(entry.get("text") or "").strip().replace("\n", " ")[:240]
                break
        lines.append(f"- [{tag}] {sender}：{snippet or '（见 memory.json）'}")
    lines.append("")
    lines.append(f"状态文件：{pdir / 'memory.json'}")

    try:
        brief_delivery.send_owner_notification(
            recipient=owner_email,
            subject=f"{display_name} · 收到 {len(notable)} 条待审反馈",
            body_text="\n".join(lines),
            dry_run=False,
        )
        return True
    except Exception as exc:
        sys.stderr.write(f"[warn] failed to notify owner of pending feedback: {exc}\n")
        return False


def _mcp_healthz_url(mcp_url: str) -> str:
    parsed = urllib.parse.urlsplit(mcp_url.strip())
    path = parsed.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[:-4] + "/healthz"
    else:
        path = path + "/healthz"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def preflight_check(
    project_id: str,
    *,
    edition: str = "auto",
    state_root: Path | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Zero-cost readiness check for Tencent Cloud or local scheduled execution."""
    day = today or dt.datetime.now(TZ).date()
    pdir = brief_models.project_dir(project_id, root=state_root)
    checks: dict[str, dict[str, Any]] = {}
    summary: dict[str, Any] = {
        "project_id": project_id,
        "today_cst": day.isoformat(),
        "is_first_monday": brief_models.is_first_monday(day),
        "requested_edition": edition,
        "state_dir": str(pdir),
    }

    # 1. PyYAML
    try:
        import yaml  # type: ignore

        checks["pyyaml"] = {"ok": True, "version": getattr(yaml, "__version__", "unknown")}
    except Exception as exc:
        checks["pyyaml"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 2. Profile & edition resolution
    eff_profile: dict[str, Any] = {}
    ed_meta: dict[str, Any] = {}
    try:
        raw_profile = brief_models.load_profile(pdir)
        eff_profile, ed_meta = brief_models.resolve_edition_profile(raw_profile, edition, today=day)
        conns = eff_profile.get("connectors") or {}
        enabled_conns = [k for k, v in conns.items() if isinstance(v, dict) and v.get("enabled")]
        col_mode = str((eff_profile.get("collection") or {}).get("mode") or "local").strip().lower()
        delivery_cfg = eff_profile.get("delivery") or {}
        summary.update(
            {
                "resolved_edition": ed_meta.get("edition") or "default",
                "edition_title": ed_meta.get("edition_title") or "市场与策略简报",
                "profile_rev": brief_models.current_profile_rev(eff_profile),
                "collection_mode": col_mode,
                "enabled_connectors": enabled_conns,
                "recipient": delivery_cfg.get("recipient"),
                "cc": delivery_cfg.get("cc") or [],
                "subject_prefix": delivery_cfg.get("subject_prefix"),
                "window_label": delivery_cfg.get("window_label"),
                "last_receipt_status": _read_json(pdir / "receipts" / "latest.json").get("status"),
            }
        )
        checks["profile"] = {"ok": True, "resolved_edition": summary["resolved_edition"]}
    except Exception as exc:
        checks["profile"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 3. DMXAPI key
    try:
        brief_connectors._load_dmx_key()
        checks["dmxapi"] = {"ok": True}
    except Exception as exc:
        checks["dmxapi"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 4. Mail credentials
    try:
        creds = brief_delivery._load_mail_creds()
        checks["mailer"] = {
            "ok": True,
            "user": creds["user"],
            "smtp_host": creds["smtp_host"],
            "smtp_port": creds["smtp_port"],
            "smtp_security": creds.get("smtp_security", "ssl"),
            "imap_host": creds["imap_host"],
            "imap_port": creds["imap_port"],
            "source": creds.get("source", ""),
        }
    except Exception as exc:
        checks["mailer"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 5. Static publish config (when enabled)
    if (eff_profile.get("delivery") or {}).get("publish_readonly_web", True):
        try:
            cfg = brief_delivery._load_status_push_cfg()
            mode = cfg.get("STATUS_PUSH_MODE", "").strip().lower()
            local_dir = cfg.get("STATUS_PUSH_LOCAL_DIR", "").strip()
            use_local = mode == "local" or (bool(local_dir) and not cfg.get("STATUS_PUSH_SSH_HOST"))
            if use_local:
                base_dir = Path(local_dir or cfg.get("STATUS_PUSH_REMOTE_DIR", "")).expanduser()
                writable = base_dir.exists() and os.access(base_dir, os.W_OK)
                has_url = bool(cfg.get("STATUS_PUSH_PATH") or cfg.get("STATUS_PUSH_URL"))
                checks["static_publish"] = {
                    "ok": bool(writable and has_url),
                    "mode": "local",
                    "dir": str(base_dir),
                    "writable": writable,
                    "has_public_path": has_url,
                }
            else:
                missing = [
                    k
                    for k in ("STATUS_PUSH_SSH_HOST", "STATUS_PUSH_SSH_KEY", "STATUS_PUSH_REMOTE_DIR", "STATUS_PUSH_URL")
                    if not cfg.get(k)
                ]
                checks["static_publish"] = {
                    "ok": not missing,
                    "mode": "ssh",
                    "missing": missing,
                }
        except Exception as exc:
            checks["static_publish"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    else:
        checks["static_publish"] = {"ok": True, "mode": "disabled"}

    # 6. MCP check (only if effective edition uses MCP for at least one enabled remote connector)
    col_cfg = eff_profile.get("collection") or {}
    col_mode = str(col_cfg.get("mode") or "local").strip().lower()
    conns = eff_profile.get("connectors") or {}
    enabled_remote = [
        k
        for k, v in conns.items()
        if k not in brief_mcp.LOCAL_ONLY_CONNECTORS and isinstance(v, dict) and v.get("enabled")
    ]
    if col_mode == "mcp" and enabled_remote:
        mcp_cfg = col_cfg.get("mcp") if isinstance(col_cfg.get("mcp"), dict) else {}
        mcp_url = str(mcp_cfg.get("url") or os.environ.get("SOCIAL_FETCH_MCP_URL") or brief_mcp.DEFAULT_MCP_URL)
        tok = brief_mcp.resolve_mcp_token(mcp_cfg)
        healthz_url = _mcp_healthz_url(mcp_url)
        health_ok = False
        health_err = ""
        try:
            with urllib.request.urlopen(urllib.request.Request(healthz_url), timeout=8) as resp:
                health_ok = resp.status == 200
        except Exception as exc:
            health_err = f"{type(exc).__name__}: {exc}"
        checks["social_fetch_mcp"] = {
            "ok": bool(tok and health_ok),
            "url": mcp_url,
            "healthz_url": healthz_url,
            "token_present": bool(tok),
            "healthz_ok": health_ok,
            "remote_connectors": enabled_remote,
            **({"error": health_err} if health_err else {}),
        }
    else:
        checks["social_fetch_mcp"] = {
            "ok": True,
            "skipped": True,
            "reason": "no paid remote connectors enabled in resolved edition",
        }

    all_ok = all(bool(item.get("ok")) for item in checks.values())
    return {"ok": all_ok, "summary": summary, "checks": checks}


def run_scheduled_project(
    project_id: str,
    *,
    edition: str = "auto",
    force: bool = False,
    dry_run: bool = False,
    no_publish: bool = False,
    no_poll: bool = False,
    state_root: Path | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Run a scheduled adaptive brief safely with flock, same-day idempotency, and owner-only failure alerts."""
    started_at = _now_iso()
    day = today or dt.datetime.now(TZ).date()
    today_str = day.isoformat()
    pdir = brief_models.project_dir(project_id, root=state_root)

    raw_profile = brief_models.load_profile(pdir)
    eff_profile, ed_meta = brief_models.resolve_edition_profile(raw_profile, edition, today=day)
    resolved_edition = ed_meta.get("edition") or "default"
    display_name = str(eff_profile.get("display_name") or project_id)
    delivery_cfg = eff_profile.get("delivery") or {}
    owner_email = str(delivery_cfg.get("recipient") or "mika.wang@yggbi.com")

    lock_path = pdir / "locks" / "scheduled.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.close()
        return {
            "project_id": project_id,
            "edition": resolved_edition,
            "date": today_str,
            "status": "skipped_locked",
        }

    latest_receipt_path = pdir / "receipts" / "latest.json"
    edition_receipt_path = pdir / "receipts" / f"{resolved_edition}.json"

    try:
        prev = _read_json(latest_receipt_path)
        if not dry_run and not force and prev.get("date") == today_str and prev.get("status") == "verified":
            return {
                "project_id": project_id,
                "edition": resolved_edition,
                "date": today_str,
                "status": "skipped_existing_run",
                "existing_edition": prev.get("edition"),
                "existing_issue_id": prev.get("issue_id"),
            }

        res = brief_cli.run_issue(
            project_id,
            edition=ed_meta.get("edition") or None,
            send_email=not dry_run,
            publish_web=not no_publish,
            poll_replies_first=not no_poll,
            state_root=state_root,
            today=day,
        )

        feedback_notified = False
        if not dry_run:
            feedback_notified = _notify_owner_pending_feedback(
                pdir,
                display_name=display_name,
                owner_email=owner_email,
                poll_summary=res.get("poll_summary") or {},
            )

        receipt = {
            "project_id": project_id,
            "edition": resolved_edition,
            "date": today_str,
            "started_at": started_at,
            "finished_at": _now_iso(),
            "status": "dry_run_ok" if dry_run else "verified",
            "issue_id": res.get("issue_id"),
            "profile_rev": res.get("profile_rev"),
            "subject": res.get("subject"),
            "recipient": res.get("recipient"),
            "cc": res.get("cc"),
            "evidence_url": res.get("evidence_url"),
            "findings_count": res.get("findings_count"),
            "facts_collected": res.get("facts_collected"),
            "metrics_collected": res.get("metrics_collected"),
            "connector_statuses": res.get("connector_statuses"),
            "llm_meta": res.get("llm_meta"),
            "poll_matched": (res.get("poll_summary") or {}).get("matched", 0),
            "feedback_notified_owner": feedback_notified,
        }
        if not dry_run:
            _write_json_600(latest_receipt_path, receipt)
            _write_json_600(edition_receipt_path, receipt)
        return receipt
    except Exception as exc:
        tb = traceback.format_exc()
        receipt = {
            "project_id": project_id,
            "edition": resolved_edition,
            "date": today_str,
            "started_at": started_at,
            "finished_at": _now_iso(),
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }
        if not dry_run:
            _write_json_600(latest_receipt_path, receipt)
            _write_json_600(edition_receipt_path, receipt)
        sys.stderr.write(tb + "\n")
        if not dry_run:
            try:
                brief_delivery.send_owner_notification(
                    recipient=owner_email,
                    subject=f"{display_name} · {today_str} 定时运行失败告警（未抄送团队）",
                    body_text=(
                        f"{display_name} 定时情报任务运行失败：\n\n"
                        f"- 项目：{project_id}\n"
                        f"- 档位：{resolved_edition}\n"
                        f"- 日期：{today_str}\n"
                        f"- 错误：{type(exc).__name__}: {exc}\n"
                        f"- 排查命令：journalctl -u adaptive-brief@{project_id}.service -n 80 --no-pager\n\n"
                        f"本告警仅发给主理人，未向团队抄送异常邮件。"
                    ),
                    dry_run=False,
                )
            except Exception as mail_exc:
                sys.stderr.write(f"[warn] failure alert email also failed: {mail_exc}\n")
        return receipt
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fd.close()


def poll_claims_for_project(
    project_id: str,
    *,
    state_root: Path | None = None,
    lookback_days: int = 14,
    publish_web: bool = True,
    verify_public_url: bool = True,
) -> dict[str, Any]:
    """Zero-LLM IMAP poll for claim/unclaim replies; immediately regenerates seeds_latest.json & archive.html."""
    pdir = brief_models.project_dir(project_id, root=state_root)
    profile = brief_models.load_profile(pdir)
    delivery_cfg = profile.get("delivery") or {}
    poll_res = brief_delivery.poll_imap_replies(
        pdir,
        lookback_days=lookback_days,
        claims_only=True,
    )
    claim_updates = [
        r
        for r in (poll_res.get("results") or [])
        if isinstance(r, dict) and r.get("status") == "claim_updated"
    ]
    archive_res: dict[str, Any] | None = None
    if claim_updates:
        should_publish = bool(publish_web and delivery_cfg.get("publish_archive", False))
        archive_res = brief_archive.rebuild_archive_and_exports(
            pdir,
            publish_web=should_publish,
            verify_public_url=verify_public_url,
        )
    return {
        "project_id": project_id,
        "polled_at": _now_iso(),
        "status": poll_res.get("status", "ok"),
        "scanned": poll_res.get("scanned", 0),
        "claims_updated": len(claim_updates),
        "results": claim_updates,
        "archive_refreshed": archive_res is not None,
        "archive": archive_res,
    }


def _claim_poll_due(pdir: Path, cur: dt.datetime, interval_minutes: int) -> bool:
    if interval_minutes <= 0:
        return True
    state = _read_json(pdir / "receipts" / "last_claim_poll.json")
    raw_ts = str(state.get("polled_at") or "").strip()
    if not raw_ts:
        return True
    try:
        last_dt = dt.datetime.fromisoformat(raw_ts)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=TZ)
        elapsed_min = (cur - last_dt.astimezone(TZ)).total_seconds() / 60.0
        return elapsed_min >= float(interval_minutes)
    except Exception:
        return True


def _weekly_feedback_agg_due(pdir: Path, cur: dt.datetime) -> bool:
    """Return True on Sunday CST (>= 03:00) if not yet run today, or if >= 7 days elapsed."""
    state = _read_json(pdir / "receipts" / "last_feedback_agg.json")
    raw_ts = str(state.get("ran_at") or "").strip()
    if cur.weekday() != 6 or cur.hour < 3:
        return False
    if not raw_ts:
        return True
    try:
        last_dt = dt.datetime.fromisoformat(raw_ts)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=TZ)
        last_cst = last_dt.astimezone(TZ)
        return last_cst.date() != cur.date()
    except Exception:
        return True


def _run_weekly_feedback_agg_safe(pid: str, pdir: Path, cur: dt.datetime) -> dict[str, Any] | None:
    """Best-effort weekly Content Studio feedback aggregation (never blocks brief dispatch)."""
    try:
        from insightbot.content_studio.feedback_aggregator import run_weekly_aggregation
        from insightbot.content_studio.tenants import TenantRegistry

        reg = TenantRegistry()
        tenant = reg.get(pid)
        if tenant is None:
            return None
        res = run_weekly_aggregation(tenant, now=cur)
        _write_json_600(
            pdir / "receipts" / "last_feedback_agg.json",
            {"ran_at": cur.isoformat(timespec="seconds"), "status": "ok", **res},
        )
        return res
    except Exception as exc:
        _write_json_600(
            pdir / "receipts" / "last_feedback_agg.json",
            {
                "ran_at": cur.isoformat(timespec="seconds"),
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


def dispatch_due_projects(
    state_root: Path | None = None,
    *,
    now: dt.datetime | None = None,
    catchup_minutes: int = 20,
    claim_poll_interval_minutes: int = 15,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Scan all adaptive_brief projects, run periodic zero-LLM claim polls, and execute due schedules."""
    cur = (now.astimezone(TZ) if now and now.tzinfo else (now.replace(tzinfo=TZ) if now else dt.datetime.now(TZ)))
    today_str = cur.date().isoformat()
    root = state_root or brief_models.DEFAULT_STATE_ROOT
    ran: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    claim_polls: list[dict[str, Any]] = []

    if not root.is_dir():
        return {
            "checked_at": cur.isoformat(timespec="seconds"),
            "projects_scanned": 0,
            "ran": ran,
            "skipped": skipped,
            "claim_polls": claim_polls,
        }

    for pdir in sorted(p for p in root.iterdir() if p.is_dir() and (p / "profile.yaml").is_file()):
        pid = pdir.name
        try:
            profile = brief_models.load_profile(pdir)
        except Exception as exc:
            skipped.append({"project_id": pid, "reason": f"invalid_profile: {type(exc).__name__}: {exc}"})
            continue

        # Lightweight periodic zero-LLM claim poll (every ~15 min, tracked via timestamp file)
        delivery_cfg = profile.get("delivery") or {}
        if not dry_run and (delivery_cfg.get("publish_archive") or delivery_cfg.get("claim_poll_enabled")):
            if _claim_poll_due(pdir, cur, claim_poll_interval_minutes):
                try:
                    cp_res = poll_claims_for_project(
                        pid,
                        state_root=root,
                        publish_web=bool(delivery_cfg.get("publish_archive", False)),
                    )
                    _write_json_600(
                        pdir / "receipts" / "last_claim_poll.json",
                        {
                            "polled_at": cur.isoformat(timespec="seconds"),
                            "status": cp_res.get("status"),
                            "claims_updated": cp_res.get("claims_updated", 0),
                            "archive_refreshed": cp_res.get("archive_refreshed", False),
                        },
                    )
                    claim_polls.append(
                        {
                            "project_id": pid,
                            "status": cp_res.get("status"),
                            "claims_updated": cp_res.get("claims_updated", 0),
                            "archive_refreshed": cp_res.get("archive_refreshed", False),
                        }
                    )
                except Exception as exc:
                    _write_json_600(
                        pdir / "receipts" / "last_claim_poll.json",
                        {
                            "polled_at": cur.isoformat(timespec="seconds"),
                            "status": "error",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                    claim_polls.append({"project_id": pid, "status": "error", "error": f"{type(exc).__name__}: {exc}"})

        # Non-blocking weekly Sunday silent feedback aggregation tick
        if not dry_run and _weekly_feedback_agg_due(pdir, cur):
            _run_weekly_feedback_agg_safe(pid, pdir, cur)

        prev = _read_json(pdir / "receipts" / "latest.json")
        if not dry_run and prev.get("date") == today_str and prev.get("status") == "verified":
            skipped.append({"project_id": pid, "reason": "already_verified_today", "issue_id": prev.get("issue_id")})
            continue

        due, reason = brief_models.is_schedule_due(profile, now=cur, catchup_minutes=catchup_minutes)
        if not due:
            skipped.append({"project_id": pid, "reason": reason})
            continue

        res = run_scheduled_project(
            pid,
            edition="auto",
            dry_run=dry_run,
            state_root=root,
            today=cur.date(),
        )
        ran.append(
            {
                "project_id": pid,
                "edition": res.get("edition"),
                "status": res.get("status"),
                "issue_id": res.get("issue_id"),
                "error": res.get("error"),
            }
        )

    return {
        "checked_at": cur.isoformat(timespec="seconds"),
        "projects_scanned": len(ran) + len(skipped),
        "ran": ran,
        "skipped": skipped,
        "claim_polls": claim_polls,
    }
