"""CLI entrypoint for the Unified Adaptive Intelligence Briefing Engine (MVP)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import secrets
from typing import Any
from zoneinfo import ZoneInfo

from .adhoc import DEFAULT_ADHOC_CONNECTORS, list_connectors_status, run_adhoc
from .archive import rebuild_archive_and_exports
from .connectors import collect_all
from .delivery import (
    build_public_url,
    poll_imap_replies,
    process_feedback,
    publish_evidence_page,
    record_episode,
    send_brief_email,
    test_mail_connection,
)
from .mcp_client import collect_via_mcp
from .models import load_memory, load_profile, project_dir, resolve_edition_profile
from .renderer import render_email_html, render_email_text, render_evidence_html
from .synthesizer import synthesize_brief

TZ = ZoneInfo("Asia/Shanghai")


def run_issue(
    project_id: str,
    *,
    edition: str | None = None,
    round_label: str | None = None,
    window_label: str | None = None,
    collection_mode: str | None = None,
    send_email: bool = True,
    publish_web: bool = True,
    poll_replies_first: bool = True,
    state_root: Path | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Execute one full adaptive briefing round: poll replies -> collect -> synthesize -> publish -> email -> record."""
    pdir = project_dir(project_id, root=state_root)
    poll_summary: dict[str, Any] = {"status": "skipped"}
    if poll_replies_first:
        try:
            poll_summary = poll_imap_replies(pdir)
        except Exception as exc:
            poll_summary = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    raw_profile = load_profile(pdir)
    profile, ed_meta = resolve_edition_profile(raw_profile, edition, today=today)
    resolved_edition = ed_meta.get("edition") or ""
    edition_title = ed_meta.get("edition_title") or ""
    edition_focus = ed_meta.get("edition_focus") or ""

    memory = load_memory(pdir)
    delivery_cfg = profile.get("delivery") or {}
    effective_window = (
        str(window_label).strip()
        if window_label
        else str(delivery_cfg.get("window_label") or "近 30 天公开网页与社媒")
    )
    episodes = memory.get("episodes") or []
    r_num = len(episodes) + 1
    r_label = round_label or f"R{r_num}"
    today_ymd = (today or dt.datetime.now(TZ).date()).strftime("%Y%m%d")
    issue_id = f"{today_ymd}-{r_label.lower()}-{secrets.token_hex(2)}"

    # Collect previously cited URLs so connectors prioritize fresh evidence
    exclude_urls: set[str] = set()
    for ep in episodes[-3:]:
        exclude_urls.update(ep.get("cited_urls") or [])

    # Hydrate local per-project paths & full-history pool dedup on the in-memory effective profile
    conns_cfg = profile.get("connectors") if isinstance(profile.get("connectors"), dict) else {}
    if isinstance(conns_cfg.get("book_pool"), dict):
        bp_cfg = conns_cfg["book_pool"]
        bp_cfg.setdefault("project_dir", str(pdir))
        raw_cards_path = str(bp_cfg.get("cards_path") or "").strip()
        if raw_cards_path and not Path(raw_cards_path).expanduser().is_absolute():
            bp_cfg["cards_path"] = str(pdir / raw_cards_path)
        elif not raw_cards_path:
            bp_cfg["cards_path"] = str(pdir / "book_cards.yaml")
        bp_cfg.setdefault("used_pool_ids", list(memory.get("used_pool_ids") or []))
    if isinstance(conns_cfg.get("xiaoyuzhou_podcast"), dict):
        pod_cfg = conns_cfg["xiaoyuzhou_podcast"]
        raw_src_file = str(pod_cfg.get("sources_file") or "").strip()
        if raw_src_file and not Path(raw_src_file).expanduser().is_absolute():
            pod_cfg["sources_file"] = str(pdir / raw_src_file)
        elif not raw_src_file and not pod_cfg.get("sources") and (pdir / "podcast_sources.yaml").is_file():
            pod_cfg["sources_file"] = str(pdir / "podcast_sources.yaml")
        tax_pillars = ((profile.get("procedural") or {}).get("taxonomy") or {}).get("pillars")
        if not pod_cfg.get("pillars") and isinstance(tax_pillars, list) and tax_pillars:
            pod_cfg["pillars"] = list(tax_pillars)

    collection_cfg = profile.get("collection") or {}
    effective_mode = str(collection_mode or collection_cfg.get("mode") or "local").strip().lower()
    if effective_mode == "mcp":
        text_facts, metric_facts, conn_statuses = collect_via_mcp(profile, exclude_urls=exclude_urls)
    else:
        effective_mode = "local"
        text_facts, metric_facts, conn_statuses = collect_all(profile, exclude_urls=exclude_urls)

    adjustment_banner = str(memory.get("pending_adjustment_banner") or "").strip()
    brief = synthesize_brief(
        profile,
        episodes,
        text_facts,
        metric_facts,
        conn_statuses,
        issue_id=issue_id,
        round_label=r_label,
        window_label=effective_window,
        adjustment_banner=adjustment_banner,
        edition=resolved_edition,
        edition_title=edition_title,
        edition_focus=edition_focus,
    )

    brief.studio_url = str(delivery_cfg.get("studio_url") or "").strip()

    publish_archive_enabled = bool(delivery_cfg.get("publish_archive", False))
    if publish_web and publish_archive_enabled:
        try:
            brief.archive_url = build_public_url(f"briefs/{project_id}-archive.html")
        except Exception:
            brief.archive_url = ""

    # Render back-layer read-only evidence page and publish
    evidence_html = render_evidence_html(brief)
    out_dir = pdir / "issues" / issue_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "evidence.html").write_text(evidence_html, encoding="utf-8")

    if publish_web and (profile.get("delivery") or {}).get("publish_readonly_web", True):
        token = f"{project_id}-{today_ymd}-{secrets.token_urlsafe(8)}"
        url, tok = publish_evidence_page(evidence_html, token=token)
        brief.evidence_url = url
        brief.evidence_token = tok

    # Render front-layer email (referencing live HTTPS read-only URL)
    email_html = render_email_html(brief, internal_mode=True)
    email_text = render_email_text(brief)
    (out_dir / "email.html").write_text(email_html, encoding="utf-8")
    (out_dir / "brief.json").write_text(
        json.dumps(brief.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    # Backend ops/run telemetry kept strictly separate from reader-facing HTML
    run_log = {
        "issue_id": issue_id,
        "edition": resolved_edition,
        "round_label": r_label,
        "generated_at": brief.generated_at,
        "profile_rev": brief.profile_rev,
        "collection_mode": effective_mode,
        "connector_statuses": [c.to_dict() for c in brief.connector_statuses],
        "llm_meta": brief.llm_meta,
        "active_guidelines": brief.active_guidelines,
        "poll_summary": poll_summary,
    }
    (out_dir / "run_log.json").write_text(
        json.dumps(run_log, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    recipient = str(delivery_cfg.get("recipient") or "mika.wang@yggbi.com")
    cc = [str(e).strip() for e in (delivery_cfg.get("cc") or []) if str(e).strip()]
    prefix = str(delivery_cfg.get("subject_prefix") or f"{brief.display_name} · {edition_title or '市场与策略简报'}")
    raw_hl = brief.findings[0].headline if brief.findings else "本期核心观察"
    headline_hint = raw_hl if len(raw_hl) <= 34 else (raw_hl[:33] + "…")
    subject = f"{prefix}｜{headline_hint}"

    msg_id = send_brief_email(
        recipient=recipient,
        subject=subject,
        plain_body=email_text,
        html_body=email_html,
        cc=cc,
        sender_label=f"YGGBi Strategy · {brief.display_name}",
        dry_run=not send_email,
    )

    ep = record_episode(pdir, brief, message_id=msg_id, subject=subject)

    archive_res: dict[str, Any] | None = None
    if publish_archive_enabled:
        archive_res = rebuild_archive_and_exports(
            pdir,
            publish_web=publish_web,
            archive_url=brief.archive_url,
        )
        if archive_res.get("archive_url"):
            brief.archive_url = archive_res["archive_url"]

    return {
        "issue_id": issue_id,
        "edition": resolved_edition,
        "round_label": r_label,
        "profile_rev": brief.profile_rev,
        "subject": subject,
        "recipient": recipient,
        "cc": cc,
        "email_sent": send_email,
        "message_id": msg_id,
        "evidence_url": brief.evidence_url,
        "archive_url": brief.archive_url,
        "studio_url": brief.studio_url,
        "local_dir": str(out_dir),
        "findings_count": len(brief.findings),
        "finding_headlines": [f.headline for f in brief.findings],
        "facts_collected": len(brief.text_facts),
        "metrics_collected": len(brief.metric_facts),
        "connector_statuses": [c.to_dict() for c in brief.connector_statuses],
        "llm_meta": brief.llm_meta,
        "adjustment_banner": adjustment_banner,
        "poll_summary": poll_summary,
        "archive": archive_res,
        "episode": ep.to_dict(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="InsightBot Adaptive Briefing Engine CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run one full briefing round")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--edition", default=None, help="Edition key (e.g. daily, monthly_xhs, or auto)")
    p_run.add_argument("--round-label", default=None)
    p_run.add_argument("--window", default=None)
    p_run.add_argument("--collection-mode", choices=["local", "mcp"], default=None, help="Override profile collection.mode")
    p_run.add_argument("--dry-run", action="store_true", help="Skip SMTP email send")
    p_run.add_argument("--no-publish", action="store_true", help="Skip static HTML publish")
    p_run.add_argument("--no-poll", action="store_true", help="Skip IMAP reply poll before run")

    p_sched = sub.add_parser(
        "run-scheduled",
        help="Production scheduled entrypoint with flock, same-day idempotency, preflight check, and owner alerts",
    )
    p_sched.add_argument("--project", required=True)
    p_sched.add_argument("--edition", default="auto", help="Edition key or 'auto' (default: auto)")
    p_sched.add_argument("--check", action="store_true", help="Zero-cost preflight check without running connectors")
    p_sched.add_argument("--force", action="store_true", help="Bypass same-day idempotency guard")
    p_sched.add_argument("--dry-run", action="store_true", help="Run full pipeline without sending email or writing receipts")
    p_sched.add_argument("--no-publish", action="store_true", help="Skip static HTML publish")
    p_sched.add_argument("--no-poll", action="store_true", help="Skip IMAP reply poll before run")

    p_disp = sub.add_parser(
        "dispatch",
        help="Scan all adaptive_brief projects and run any whose profile.yaml schedule is due",
    )
    p_disp.add_argument("--catchup-minutes", type=int, default=20, help="Window in minutes after scheduled time (default: 20)")
    p_disp.add_argument("--dry-run", action="store_true", help="Run due projects without sending email or writing receipts")
    p_disp.add_argument("--state-root", default=None, help="Override adaptive projects directory")

    p_mail = sub.add_parser("mail-test", help="Verify domestic SMTP + bounded IMAP connectivity")
    p_mail.add_argument("--to", required=True, help="Owner email address to receive the test email")
    p_mail.add_argument("--no-send", action="store_true", help="Verify SMTP/IMAP login only without sending an email")
    p_mail.add_argument("--lookback-days", type=int, default=7, help="IMAP SINCE lookback window in days")

    p_poll = sub.add_parser("poll-feedback", help="Poll IMAP inbox for email replies")
    p_poll.add_argument("--project", required=True)
    p_poll.add_argument("--lookback-days", type=int, default=14)

    p_claims = sub.add_parser(
        "poll-claims",
        help="Lightweight zero-LLM IMAP poll for seed claim/unclaim replies + immediate archive/seeds refresh",
    )
    p_claims.add_argument("--project", required=True)
    p_claims.add_argument("--lookback-days", type=int, default=14)
    p_claims.add_argument("--no-publish", action="store_true", help="Rebuild local exports without static HTML publish")
    p_claims.add_argument("--state-root", default=None, help="Override adaptive projects directory")

    p_fb = sub.add_parser("apply-feedback", help="Feed a reply text directly into the feedback reconciler")
    p_fb.add_argument("--project", required=True)
    p_fb.add_argument("--sender", required=True)
    p_fb.add_argument("--text", required=True)
    p_fb.add_argument("--channel", default="email_reply_test")

    sub.add_parser("connectors", help="List pluggable connectors and local credential readiness")

    p_adhoc = sub.add_parser("adhoc", help="Run a lightweight one-off multi-platform collection (and optional brief)")
    p_adhoc.add_argument("--topic", required=True, help="Analysis subject or brand topic")
    p_adhoc.add_argument(
        "--keywords",
        action="append",
        default=[],
        help="Search keywords (repeatable or comma-separated; defaults to --topic)",
    )
    p_adhoc.add_argument(
        "--queries",
        action="append",
        default=[],
        help="Optional web_search queries (repeatable or comma-separated; defaults to --keywords)",
    )
    p_adhoc.add_argument(
        "--connectors",
        action="append",
        default=[],
        help=f"Comma-separated connectors or short aliases like xhs,douyin,wechat (default: {','.join(DEFAULT_ADHOC_CONNECTORS)})",
    )
    p_adhoc.add_argument(
        "--with-web",
        action="store_true",
        help="Opt-in: also include DMXAPI web_search (off by default)",
    )
    p_adhoc.add_argument("--rss-feeds", action="append", default=[], help="RSS/Atom feed URLs when rss connector is enabled")
    p_adhoc.add_argument("--tikhub-platform", default="xiaohongshu", help="TikHub platform: xiaohongshu or douyin")
    p_adhoc.add_argument("--question", action="append", default=[], help="Optional guiding question for --synthesize")
    p_adhoc.add_argument("--window", default="近 30 天公开社媒与平台数据", help="Observation window label")
    p_adhoc.add_argument("--max-calls", type=int, default=2, help="Max search calls per connector (default: 2)")
    p_adhoc.add_argument(
        "--synthesize",
        action="store_true",
        help="Also run LLM synthesis to render brief.md & local evidence.html (default: collect evidence only)",
    )
    p_adhoc.add_argument("--out-dir", default=None, help="Output directory (default: ./adhoc-runs/<timestamp>-<slug>)")

    args = parser.parse_args(argv)
    if args.cmd == "run":
        res = run_issue(
            args.project,
            edition=args.edition,
            round_label=args.round_label,
            window_label=args.window,
            collection_mode=args.collection_mode,
            send_email=not args.dry_run,
            publish_web=not args.no_publish,
            poll_replies_first=not args.no_poll,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "run-scheduled":
        from .runner import preflight_check, run_scheduled_project

        if args.check:
            res = preflight_check(args.project, edition=args.edition)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        res = run_scheduled_project(
            args.project,
            edition=args.edition,
            force=args.force,
            dry_run=args.dry_run,
            no_publish=args.no_publish,
            no_poll=args.no_poll,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1 if res.get("status") == "failed" else 0
    if args.cmd == "dispatch":
        from .runner import dispatch_due_projects

        res = dispatch_due_projects(
            state_root=Path(args.state_root).expanduser() if args.state_root else None,
            catchup_minutes=args.catchup_minutes,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        has_failed = any(item.get("status") == "failed" for item in (res.get("ran") or []))
        return 1 if has_failed else 0
    if args.cmd == "mail-test":
        res = test_mail_connection(
            args.to,
            send_test=not args.no_send,
            lookback_days=args.lookback_days,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "poll-feedback":
        res = poll_imap_replies(project_dir(args.project), lookback_days=args.lookback_days)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "poll-claims":
        from .runner import poll_claims_for_project

        res = poll_claims_for_project(
            args.project,
            state_root=Path(args.state_root).expanduser() if args.state_root else None,
            lookback_days=args.lookback_days,
            publish_web=not args.no_publish,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "apply-feedback":
        res = process_feedback(
            project_dir(args.project),
            sender_email=args.sender,
            feedback_text=args.text,
            source_channel=args.channel,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "connectors":
        print(json.dumps({"connectors": list_connectors_status()}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "adhoc":
        res = run_adhoc(
            args.topic,
            keywords=args.keywords or None,
            web_queries=args.queries or None,
            connectors=args.connectors or None,
            include_web=args.with_web,
            rss_feeds=args.rss_feeds or None,
            tikhub_platform=args.tikhub_platform,
            questions=args.question or None,
            window_label=args.window,
            max_calls=args.max_calls,
            synthesize=args.synthesize,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
