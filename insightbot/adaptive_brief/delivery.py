"""Delivery (static read-only HTML publish + SMTP email) and email-reply light self-learning loop."""

from __future__ import annotations

import base64
import datetime as dt
import email
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
import html as html_lib
import imaplib
import json
import os
from pathlib import Path
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
from typing import Any
import urllib.request
from zoneinfo import ZoneInfo

from .models import (
    BriefPackage,
    EpisodicSlice,
    current_profile_rev,
    load_memory,
    load_profile,
    next_profile_rev,
    now_cst_iso,
    save_memory,
    save_profile,
)

from . import _llm as dmx_llm

TZ = ZoneInfo("Asia/Shanghai")
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
STATUS_PUSH_ENV = Path.home() / ".config/automationhub/status-push.env"
MAILER_ENV = Path.home() / ".config/automationhub/mailer.env"
GMAIL_ENV = Path.home() / ".config/workmail/gmail.env"
DEFAULT_PUBLIC_ORIGIN = "https://mika.wang"


def _parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _load_status_push_cfg() -> dict[str, str]:
    cfg = _parse_env(STATUS_PUSH_ENV)
    for key in (
        "STATUS_PUSH_MODE",
        "STATUS_PUSH_LOCAL_DIR",
        "STATUS_PUSH_SSH_HOST",
        "STATUS_PUSH_SSH_KEY",
        "STATUS_PUSH_REMOTE_DIR",
        "STATUS_PUSH_PATH",
        "STATUS_PUSH_URL",
        "BRIEF_PUBLIC_ORIGIN",
    ):
        val = os.environ.get(key, "").strip()
        if val:
            cfg[key] = val
    return cfg


def build_public_url(rel_path: str, *, cfg: dict[str, str] | None = None) -> str:
    """Resolve the public HTTPS URL for a published static file relative to the push root."""
    resolved = cfg if cfg is not None else _load_status_push_cfg()
    public_origin = resolved.get("BRIEF_PUBLIC_ORIGIN", DEFAULT_PUBLIC_ORIGIN).rstrip("/")
    push_path = resolved.get("STATUS_PUSH_PATH", "").strip().rstrip("/")
    if push_path:
        base_url = f"{public_origin}/{push_path.lstrip('/')}"
    elif resolved.get("STATUS_PUSH_URL"):
        base_url = resolved["STATUS_PUSH_URL"].rstrip("/").replace("http://111.229.166.6", public_origin)
    else:
        raise RuntimeError(f"Missing STATUS_PUSH_PATH or STATUS_PUSH_URL in {STATUS_PUSH_ENV}")
    return f"{base_url}/{rel_path.lstrip('/')}"


def _atomic_publish_file(
    content_bytes: bytes,
    rel_path: str,
    *,
    cfg: dict[str, str] | None = None,
    verify_public_url: bool = True,
) -> str:
    """Atomically publish bytes to ``<root>/<rel_path>`` via local disk or SSH and return public URL."""
    resolved = cfg if cfg is not None else _load_status_push_cfg()
    clean_rel = rel_path.lstrip("/")
    rel_parent = str(Path(clean_rel).parent)
    filename = Path(clean_rel).name

    mode = resolved.get("STATUS_PUSH_MODE", "").strip().lower()
    local_dir_raw = resolved.get("STATUS_PUSH_LOCAL_DIR", "").strip()
    use_local = mode == "local" or (bool(local_dir_raw) and not resolved.get("STATUS_PUSH_SSH_HOST"))

    if use_local:
        base_local = local_dir_raw or resolved.get("STATUS_PUSH_REMOTE_DIR", "").strip()
        if not base_local:
            raise RuntimeError(f"Missing STATUS_PUSH_LOCAL_DIR in {STATUS_PUSH_ENV} or environment")
        target_dir = Path(base_local).expanduser() / ("" if rel_parent == "." else rel_parent)
        target_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = target_dir / f"{filename}.tmp"
        final_path = target_dir / filename
        tmp_path.write_bytes(content_bytes)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, final_path)
    else:
        for req in ("STATUS_PUSH_SSH_HOST", "STATUS_PUSH_SSH_KEY", "STATUS_PUSH_REMOTE_DIR", "STATUS_PUSH_URL"):
            if not resolved.get(req):
                raise RuntimeError(f"Missing {req} in {STATUS_PUSH_ENV}")

        remote_base = resolved["STATUS_PUSH_REMOTE_DIR"].rstrip("/")
        remote_dir = f"{remote_base}/{rel_parent}" if rel_parent and rel_parent != "." else remote_base
        b64_bytes = base64.b64encode(content_bytes).decode("ascii")
        remote_script = (
            "python3 -c \"\n"
            "import base64, json, os, sys, pathlib\n"
            "d = json.load(sys.stdin)\n"
            "root = pathlib.Path(d['dir'])\n"
            "root.mkdir(parents=True, exist_ok=True)\n"
            "tmp = root / (d['name'] + '.tmp')\n"
            "tmp.write_bytes(base64.b64decode(d['data']))\n"
            "os.chmod(tmp, 0o644)\n"
            "os.replace(tmp, root / d['name'])\n"
            "\""
        )
        payload = json.dumps({"dir": remote_dir, "name": filename, "data": b64_bytes})
        cmd = [
            "/usr/bin/ssh",
            "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", "ConnectTimeout=12",
            "-o", "StrictHostKeyChecking=yes",
            "-i", resolved["STATUS_PUSH_SSH_KEY"],
            resolved["STATUS_PUSH_SSH_HOST"],
            remote_script,
        ]
        res = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise RuntimeError(f"Static publish failed (exit={res.returncode}): {(res.stderr or '')[:200]}")

    public_url = build_public_url(clean_rel, cfg=resolved)
    if verify_public_url:
        req = urllib.request.Request(public_url, method="HEAD")
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Published URL check returned HTTP {resp.status}: {public_url}")
    return public_url


def publish_evidence_page(
    html_str: str,
    token: str | None = None,
    *,
    verify_public_url: bool = True,
) -> tuple[str, str]:
    """Atomically publish self-contained read-only HTML via local disk or SSH to Tencent Cloud Nginx."""
    tok = token or secrets.token_urlsafe(12)
    public_url = _atomic_publish_file(
        html_str.encode("utf-8"),
        f"briefs/{tok}.html",
        verify_public_url=verify_public_url,
    )
    return public_url, tok


def publish_archive_page(
    html_str: str,
    project_id: str,
    *,
    verify_public_url: bool = True,
) -> str:
    """Atomically publish `<project_id>-archive.html` under `briefs/`."""
    safe_pid = re.sub(r"[^a-zA-Z0-9._-]", "_", str(project_id or "project").strip()) or "project"
    return _atomic_publish_file(
        html_str.encode("utf-8"),
        f"briefs/{safe_pid}-archive.html",
        verify_public_url=verify_public_url,
    )


def _infer_msgid_domain(user_addr: str, override: str = "") -> str:
    if override.strip():
        return override.strip()
    _, addr = parseaddr(user_addr)
    if "@" in addr:
        dom = addr.split("@", 1)[1].strip()
        if dom:
            return dom
    return "insightbot.local"


def _load_mail_creds() -> dict[str, Any]:
    env = _parse_env(MAILER_ENV)
    for key in (
        "MAILER_USER",
        "MAILER_PASSWORD",
        "MAILER_SMTP_HOST",
        "MAILER_SMTP_PORT",
        "MAILER_SMTP_SECURITY",
        "MAILER_IMAP_HOST",
        "MAILER_IMAP_PORT",
        "MAILER_MESSAGE_ID_DOMAIN",
    ):
        val = os.environ.get(key, "").strip()
        if val:
            env[key] = val

    if env.get("MAILER_USER") and env.get("MAILER_PASSWORD"):
        smtp_host = env.get("MAILER_SMTP_HOST", "").strip()
        imap_host = env.get("MAILER_IMAP_HOST", "").strip()
        if not smtp_host or not imap_host:
            raise RuntimeError(
                f"MAILER_SMTP_HOST and MAILER_IMAP_HOST must be explicitly set in {MAILER_ENV} or environment"
            )
        security = env.get("MAILER_SMTP_SECURITY", "ssl").strip().lower() or "ssl"
        if security not in ("ssl", "starttls"):
            raise RuntimeError(f"Unsupported MAILER_SMTP_SECURITY={security!r} (expected 'ssl' or 'starttls')")
        default_smtp_port = 587 if security == "starttls" else 465
        return {
            "smtp_host": smtp_host,
            "smtp_port": int(env.get("MAILER_SMTP_PORT") or default_smtp_port),
            "smtp_security": security,
            "imap_host": imap_host,
            "imap_port": int(env.get("MAILER_IMAP_PORT") or 993),
            "user": env["MAILER_USER"],
            "password": env["MAILER_PASSWORD"],
            "message_id_domain": _infer_msgid_domain(
                env["MAILER_USER"], env.get("MAILER_MESSAGE_ID_DOMAIN", "")
            ),
            "source": "mailer.env",
        }

    legacy = _parse_env(GMAIL_ENV)
    if not legacy.get("EXMAIL_USER") or not legacy.get("EXMAIL_PASSWORD"):
        raise RuntimeError(f"Mail credentials not found in {MAILER_ENV} or {GMAIL_ENV}")
    return {
        "smtp_host": legacy.get("EXMAIL_SMTP_HOST", "smtp.gmail.com"),
        "smtp_port": int(legacy.get("EXMAIL_SMTP_PORT", "465")),
        "smtp_security": "ssl",
        "imap_host": legacy.get("EXMAIL_IMAP_HOST", "imap.gmail.com"),
        "imap_port": int(legacy.get("EXMAIL_IMAP_PORT", "993")),
        "user": legacy["EXMAIL_USER"],
        "password": legacy["EXMAIL_PASSWORD"],
        "message_id_domain": _infer_msgid_domain(legacy["EXMAIL_USER"]),
        "source": "gmail.env",
    }


def _smtp_send(msg: EmailMessage, creds: dict[str, Any]) -> None:
    ctx = ssl.create_default_context()
    security = str(creds.get("smtp_security") or "ssl").lower()
    if security == "starttls":
        with smtplib.SMTP(creds["smtp_host"], creds["smtp_port"], timeout=25) as smtp:
            smtp.ehlo()
            smtp.starttls(context=ctx)
            smtp.ehlo()
            smtp.login(creds["user"], creds["password"])
            smtp.send_message(msg)
    else:
        with smtplib.SMTP_SSL(creds["smtp_host"], creds["smtp_port"], timeout=25, context=ctx) as smtp:
            smtp.login(creds["user"], creds["password"])
            smtp.send_message(msg)


def _normalize_cc(recipient: str, cc: list[str] | None) -> list[str]:
    """Deduplicate CC addresses and exclude the primary recipient."""
    seen = {parseaddr(recipient)[1].strip().lower()}
    out: list[str] = []
    for raw in cc or []:
        addr = str(raw).strip()
        norm = parseaddr(addr)[1].strip().lower()
        if addr and norm and norm not in seen:
            seen.add(norm)
            out.append(addr)
    return out


def send_brief_email(
    recipient: str,
    subject: str,
    plain_body: str,
    html_body: str,
    *,
    cc: list[str] | None = None,
    sender_label: str = "InsightBot · Adaptive Brief",
    dry_run: bool = False,
) -> str:
    """Send dual-part email via SMTP SSL/STARTTLS (with optional CC) and return the generated Message-ID."""
    creds = _load_mail_creds()
    msg_id = make_msgid(domain=creds.get("message_id_domain") or _infer_msgid_domain(creds["user"]))
    cc_clean = _normalize_cc(recipient, cc)

    msg = EmailMessage()
    msg["From"] = formataddr((sender_label, creds["user"]))
    msg["To"] = recipient
    if cc_clean:
        msg["Cc"] = ", ".join(cc_clean)
    msg["Reply-To"] = creds["user"]
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    if dry_run:
        return msg_id

    _smtp_send(msg, creds)
    return msg_id


def send_owner_notification(
    recipient: str,
    subject: str,
    body_text: str,
    *,
    sender_label: str = "InsightBot · 运维提醒",
    dry_run: bool = False,
) -> str:
    """Send an owner-only ops/feedback notification using the configured mailer credentials (never CC team)."""
    creds = _load_mail_creds()
    msg_id = make_msgid(domain=creds.get("message_id_domain") or _infer_msgid_domain(creds["user"]))

    msg = EmailMessage()
    msg["From"] = formataddr((sender_label, creds["user"]))
    msg["To"] = recipient
    msg["Reply-To"] = creds["user"]
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id
    msg.set_content(body_text)
    escaped = html_lib.escape(body_text).replace("\n", "<br>")
    msg.add_alternative(
        f"<!doctype html><html><body style=\"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;"
        f"font-size:14px;line-height:1.65;color:#1e293b;\">{escaped}</body></html>",
        subtype="html",
    )

    if dry_run:
        return msg_id

    _smtp_send(msg, creds)
    return msg_id


def record_episode(
    pdir: Path,
    brief: BriefPackage,
    *,
    message_id: str,
    subject: str,
) -> EpisodicSlice:
    """Persist compact Episodic Delta Slice (NOT full raw report) to prevent Behavior Drift."""
    memory = load_memory(pdir)
    fmap = brief.fact_map()
    cited_urls: list[str] = []
    for f in brief.findings:
        for fid in f.fact_ids:
            tf = fmap.get(fid)
            if tf and tf.url not in cited_urls:
                cited_urls.append(tf.url)

    metric_snap: dict[str, Any] = {}
    if brief.metric_facts:
        for row in brief.metric_facts[0].rows:
            kw = str(row.get("关键词") or "")
            if kw:
                metric_snap[kw] = row.get("互动中位数(赞藏评分)")

    ep = EpisodicSlice(
        issue_id=brief.issue_id,
        round_label=brief.round_label,
        date=brief.generated_at[:10],
        profile_rev=brief.profile_rev,
        message_id=message_id,
        subject=subject,
        evidence_url=brief.evidence_url,
        covered_topics=[f.headline for f in brief.findings],
        key_claims=[f"{f.headline}：{f.judgment[:70]}" for f in brief.findings],
        cited_urls=cited_urls,
        metric_snapshot=metric_snap,
        adjustment_applied=brief.adjustment_banner,
        edition=brief.edition,
    )
    memory["episodes"].append(ep.to_dict())
    memory["pending_adjustment_banner"] = ""

    # Track full-history book_pool usage (cleanly resetting when a cycle completes)
    pool_facts = [tf for tf in brief.text_facts if tf.connector == "book_pool" and (tf.metrics or {}).get("book_id")]
    if pool_facts:
        used_pool = list(memory.get("used_pool_ids") or [])
        if any(bool((tf.metrics or {}).get("cycle_reset")) for tf in pool_facts):
            used_pool = []
        for tf in pool_facts:
            bid = str((tf.metrics or {}).get("book_id") or "").strip()
            if bid and bid not in used_pool:
                used_pool.append(bid)
        memory["used_pool_ids"] = used_pool

    save_memory(pdir, memory)
    return ep


# ---------------- Email-Reply Light Self-Learning Loop ----------------

RECONCILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "change_summary": {
            "type": "string",
            "description": "1句话总结本次按反馈对 Profile 做的变更，将显示在下期邮件顶部，不超过80字。",
        },
        "max_findings": {
            "type": "integer",
            "description": "单期最多保留条数（1-8）；若反馈未要求改变，保持原值。",
        },
        "updated_guidelines": {
            "type": "array",
            "description": "冲突覆写/合并后的完整当前生效指导准则列表（淘汰与新反馈冲突的旧规则，保持精炼3-6条）。",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "rule": {"type": "string"},
                    "source": {"type": "string"},
                    "updated_at": {"type": "string"},
                },
                "required": ["id", "rule", "source", "updated_at"],
                "additionalProperties": False,
            },
        },
        "retired_guidelines": {
            "type": "array",
            "items": {"type": "string"},
            "description": "本次被取代或淘汰的旧规则摘要（供审计）。",
        },
        "updated_web_queries": {
            "type": "array",
            "items": {"type": "string"},
            "description": "更新后的 3-5 条公开检索词（绝不包含客户内部报价/预算/未公开名单）。",
        },
        "updated_xhs_keywords": {
            "type": "array",
            "items": {"type": "string"},
            "description": "更新后的 2-4 条小红书检索关键词。",
        },
        "updated_xhs_comment_calls": {
            "type": "integer",
            "description": "每轮小红书评论区抓取上限（0-4）。",
        },
    },
    "required": [
        "change_summary",
        "max_findings",
        "updated_guidelines",
        "retired_guidelines",
        "updated_web_queries",
        "updated_xhs_keywords",
        "updated_xhs_comment_calls",
    ],
    "additionalProperties": False,
}


def _strip_quoted_reply(text: str) -> str:
    """Remove quoted email history, Exmail/QQ reply headers, HTML entities, and email signatures."""
    normalized = html_lib.unescape(text or "").replace("\xa0", " ")
    cleaned: list[str] = []
    for line in normalized.splitlines():
        s = line.strip()
        if s.startswith(">"):
            continue
        if re.match(
            r"^(On .+ wrote:|在 .+ 写道[：:]|.+ 在 \d{4}年.+写道[：:]|-{3,}\s*Original Message|发件人[：:]|From[：:]|Best Regards,?|Regards,?|Thanks,?|——\s*$|--\s*$)",
            s,
            re.I,
        ):
            break
        cleaned.append(line.rstrip())
    return "\n".join(cleaned).strip()


def _decode_mime_header(raw: Any) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, enc in decode_header(raw):
        if isinstance(chunk, bytes):
            codec = "utf-8" if not enc or str(enc).lower() in ("unknown-8bit", "unknown") else str(enc)
            try:
                parts.append(chunk.decode(codec, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


CLAIM_CMD_RE = re.compile(r"^(?:认领|claim)\s*[#＃]?(\d+)(?:\s*[:：\-—]?\s*(.*))?$", re.I)
UNCLAIM_CMD_RE = re.compile(r"^(?:释放|取消认领|unclaim)\s*[#＃]?(\d+)(?:\s*[:：\-—]?\s*(.*))?$", re.I)


def parse_claim_commands(clean_text: str) -> list[tuple[str, int, str]]:
    """Parse claim/unclaim lines. Returns commands ONLY when all non-empty lines are valid claim commands."""
    lines = [ln.strip() for ln in (clean_text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    commands: list[tuple[str, int, str]] = []
    for ln in lines:
        m_claim = CLAIM_CMD_RE.match(ln)
        if m_claim:
            num = int(m_claim.group(1))
            note = str(m_claim.group(2) or "").strip()
            if num >= 1:
                commands.append(("claim", num, note))
                continue
        m_unclaim = UNCLAIM_CMD_RE.match(ln)
        if m_unclaim:
            num = int(m_unclaim.group(1))
            note = str(m_unclaim.group(2) or "").strip()
            if num >= 1:
                commands.append(("unclaim", num, note))
                continue
        return []
    return commands


def _resolve_target_episode(
    episodes: list[dict[str, Any]],
    *,
    in_reply_to: str = "",
    references: str = "",
) -> dict[str, Any] | None:
    """Resolve the exact episode replied to using In-Reply-To / References, falling back to latest."""
    if not episodes:
        return None
    irt = (in_reply_to or "").strip()
    refs = (references or "").strip()
    if irt:
        for ep in reversed(episodes):
            mid = str(ep.get("message_id") or "").strip()
            if mid and (mid == irt or mid in irt):
                return ep
    if refs:
        for ep in reversed(episodes):
            mid = str(ep.get("message_id") or "").strip()
            if mid and mid in refs:
                return ep
    return episodes[-1]


def process_feedback(
    pdir: Path,
    *,
    sender_email: str,
    feedback_text: str,
    source_channel: str = "email_reply",
    reply_id: str = "",
    subject: str = "",
    in_reply_to: str = "",
    references: str = "",
    claims_only: bool = False,
) -> dict[str, Any]:
    """Enforce Sender Policy, handle zero-LLM seed claims, and reconcile trusted feedback into Profile Guidelines."""
    profile = load_profile(pdir)
    memory = load_memory(pdir)
    sender_norm = parseaddr(sender_email)[1].strip().lower()
    delivery_cfg = profile.get("delivery") or {}
    trusted = {str(e).strip().lower() for e in (delivery_cfg.get("trusted_editors") or [])}
    team_members = {str(e).strip().lower() for e in (delivery_cfg.get("team_members") or [])}

    clean_text = _strip_quoted_reply(feedback_text)
    if not clean_text:
        return {"status": "ignored_empty", "sender": sender_norm}

    is_trusted = sender_norm in trusted
    is_team = sender_norm in team_members

    # Intercept claim / unclaim commands BEFORE 3-tier LLM reconciliation so neither
    # trusted_editors nor team_members mutate profile.yaml or create pending_owner_approval noise.
    # External senders remain strictly quarantined below.
    claim_cmds = parse_claim_commands(clean_text)
    if claim_cmds and (is_trusted or is_team):
        target_ep = _resolve_target_episode(
            memory.get("episodes") or [],
            in_reply_to=in_reply_to,
            references=references,
        )
        if not target_ep or not target_ep.get("issue_id"):
            return {
                "status": "claim_no_episode",
                "sender": sender_norm,
                "profile_mutated": False,
                "note": "未找到可认领的历史期次。",
            }
        issue_id = str(target_ep["issue_id"])
        seed_claims = memory.setdefault("seed_claims", {})
        ts = now_cst_iso()
        updated: list[dict[str, Any]] = []
        for action, num, note in claim_cmds:
            finding_id = f"finding-{num}"
            seed_id = f"{issue_id}:{finding_id}"
            if action == "claim":
                rec = {
                    "seed_id": seed_id,
                    "issue_id": issue_id,
                    "finding_id": finding_id,
                    "status": "claimed",
                    "claimed_by": sender_norm,
                    "claimed_at": ts,
                    "note": note[:200],
                    "reply_id": reply_id,
                    "channel": source_channel,
                }
            else:
                rec = {
                    "seed_id": seed_id,
                    "issue_id": issue_id,
                    "finding_id": finding_id,
                    "status": "unclaimed",
                    "claimed_by": "",
                    "claimed_at": "",
                    "note": "",
                    "released_by": sender_norm,
                    "released_at": ts,
                    "reply_id": reply_id,
                    "channel": source_channel,
                }
            seed_claims[seed_id] = rec
            updated.append({"action": action, "seed_id": seed_id, "status": rec["status"], "note": rec["note"]})

        if reply_id and reply_id not in memory["processed_reply_ids"]:
            memory["processed_reply_ids"].append(reply_id)
        save_memory(pdir, memory)
        return {
            "status": "claim_updated",
            "sender": sender_norm,
            "profile_mutated": False,
            "issue_id": issue_id,
            "claims": updated,
            "note": f"已更新 {len(updated)} 条选题认领状态（未改动 Profile）。",
        }

    if claims_only:
        return {
            "status": "skipped_non_claim",
            "sender": sender_norm,
            "profile_mutated": False,
        }

    # 3-Tier Feedback Policy:
    #   1) trusted_editors (Owner) -> directly reconciles Profile
    #   2) team_members (Internal team) -> queued in team_suggestions for Owner approval
    #   3) external / client -> quarantined in pending_feedback, NEVER mutates Profile or auto-replies
    if is_team and not is_trusted:
        entry = {
            "received_at": now_cst_iso(),
            "sender": sender_norm,
            "channel": source_channel,
            "reply_id": reply_id,
            "subject": subject,
            "text": clean_text[:1000],
            "status": "pending_owner_approval",
        }
        memory["team_suggestions"].append(entry)
        if reply_id and reply_id not in memory["processed_reply_ids"]:
            memory["processed_reply_ids"].append(reply_id)
        save_memory(pdir, memory)
        return {
            "status": "queued_team_suggestion",
            "sender": sender_norm,
            "profile_mutated": False,
            "note": "内部同事反馈已入建议池，待主理人确认后纳入，未直接改写 Profile。",
        }

    if not is_trusted:
        entry = {
            "received_at": now_cst_iso(),
            "sender": sender_norm,
            "channel": source_channel,
            "reply_id": reply_id,
            "subject": subject,
            "text": clean_text[:1000],
            "status": "pending_human_review",
        }
        memory["pending_feedback"].append(entry)
        if reply_id and reply_id not in memory["processed_reply_ids"]:
            memory["processed_reply_ids"].append(reply_id)
        save_memory(pdir, memory)
        return {
            "status": "quarantined_untrusted_sender",
            "sender": sender_norm,
            "profile_mutated": False,
            "note": "外部发件人反馈已收入待审池并通知负责人，未改动 Profile 也未自动回复。",
        }

    # Trusted Editor -> Conflict-resolving Reconciliation (LangMem/Yutori pattern)
    today_str = now_cst_iso()[:10]
    prompt = "\n\n".join(
        [
            "## 当前项目 Profile（Semantic + Procedural + Connectors）",
            json.dumps(
                {
                    "semantic": profile.get("semantic"),
                    "procedural": profile.get("procedural"),
                    "connectors": profile.get("connectors"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            f"## 收到主理人 ({sender_norm}) 的最新反馈（日期 {today_str}）",
            clean_text,
        ]
    )
    instructions = (
        "你是自适应情报系统的 Profile 规则协调器（Reconciler）。\n"
        "请根据主理人的自然语言反馈，更新项目的 procedural.guidelines 与取数检索词。\n"
        "核心原则：\n"
        "1. **冲突覆写，绝不简单追加**：若新反馈与旧规则冲突（例如切换重点、改变条数上限、降低某主题权重），"
        "必须修改或淘汰旧规则并记入 retired_guidelines，确保 updated_guidelines 内部无自相矛盾且总数精炼在 3-6 条。\n"
        "2. 同步更新 updated_web_queries（3-5条）和 updated_xhs_keywords（2-4条），让下期实际采集立刻反映新重心。\n"
        "3. 隐私铁律：检索词只能使用公开品牌名、竞品名与公开话题，绝不写入任何未公开报价、预算或保密内容。\n"
        "4. 所有新建/修改的 guideline 标注 updated_at 为当日日期，source 标为 'feedback'。"
    )

    reconciled, meta = dmx_llm.call_json(
        prompt,
        RECONCILE_SCHEMA,
        schema_name="profile_reconciliation",
        instructions=instructions,
        web_search=False,
        reasoning_effort="low",
        max_output_tokens=2048,
        timeout=120,
    )

    old_rev = current_profile_rev(profile)
    new_rev = next_profile_rev(profile)
    profile["profile_rev"] = new_rev
    profile.pop("version", None)
    profile["updated_at"] = now_cst_iso()
    profile.setdefault("procedural", {})
    profile["procedural"]["max_findings"] = max(1, min(8, int(reconciled["max_findings"])))
    profile["procedural"]["guidelines"] = reconciled["updated_guidelines"]

    connectors = profile.setdefault("connectors", {})
    if "web_search" in connectors:
        connectors["web_search"]["queries"] = reconciled["updated_web_queries"][:5]
    if "justone_xhs" in connectors:
        connectors["justone_xhs"]["keywords"] = reconciled["updated_xhs_keywords"][:4]
        connectors["justone_xhs"]["max_comment_calls"] = max(
            0, min(4, int(reconciled["updated_xhs_comment_calls"]))
        )

    save_profile(pdir, profile, snapshot=True)

    change_summary = str(reconciled["change_summary"]).strip()
    memory["pending_adjustment_banner"] = change_summary
    memory["feedback_log"].append(
        {
            "applied_at": now_cst_iso(),
            "sender": sender_norm,
            "channel": source_channel,
            "reply_id": reply_id,
            "raw_feedback": clean_text[:1000],
            "from_rev": old_rev,
            "to_rev": new_rev,
            "change_summary": change_summary,
            "retired_guidelines": reconciled["retired_guidelines"],
            "llm_cost": meta.get("cost"),
        }
    )
    if reply_id and reply_id not in memory["processed_reply_ids"]:
        memory["processed_reply_ids"].append(reply_id)
    save_memory(pdir, memory)

    return {
        "status": "applied",
        "sender": sender_norm,
        "profile_mutated": True,
        "from_rev": old_rev,
        "to_rev": new_rev,
        "change_summary": change_summary,
        "retired_guidelines": reconciled["retired_guidelines"],
        "new_guidelines_count": len(reconciled["updated_guidelines"]),
        "new_queries": reconciled["updated_web_queries"],
        "new_xhs_keywords": reconciled["updated_xhs_keywords"],
    }


def _imap_since_date(lookback_days: int) -> str:
    """Format RFC3501 IMAP SINCE date (DD-Mon-YYYY) in pure English independent of system locale."""
    target = dt.datetime.now(TZ).date() - dt.timedelta(days=max(1, int(lookback_days)))
    return f"{target.day:02d}-{_IMAP_MONTHS[target.month - 1]}-{target.year}"


def _collect_subject_prefixes(profile: dict[str, Any]) -> list[str]:
    """Gather all subject prefixes across default delivery and named editions for thread matching."""
    raw_prefixes: list[str] = []
    delivery_cfg = profile.get("delivery") or {}
    for cand in (delivery_cfg.get("subject_prefix"), profile.get("display_name")):
        if cand and str(cand).strip():
            raw_prefixes.append(str(cand).strip())
    editions = profile.get("editions") or {}
    if isinstance(editions, dict):
        for ed_cfg in editions.values():
            if not isinstance(ed_cfg, dict):
                continue
            ed_deliv = ed_cfg.get("delivery") if isinstance(ed_cfg.get("delivery"), dict) else {}
            for cand in (ed_cfg.get("subject_prefix"), ed_deliv.get("subject_prefix")):
                if cand and str(cand).strip():
                    raw_prefixes.append(str(cand).strip())
    out: list[str] = []
    for p in raw_prefixes:
        if p not in out:
            out.append(p)
        base = re.sub(r"^【[^】]+】\s*", "", p).strip()
        if base and base not in out:
            out.append(base)
    return out


def _extract_email_body(msg: email.message.Message) -> str:
    """Extract plain text body, with basic HTML-to-text fallback for mobile/Exmail HTML-only replies."""
    html_fallback = ""
    if msg.is_multipart():
        for part in msg.walk():
            if "attachment" in str(part.get("Content-Disposition") or "").lower():
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if ctype == "text/plain" and decoded.strip():
                return decoded
            if ctype == "text/html" and not html_fallback and decoded.strip():
                html_fallback = decoded
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_fallback = decoded
            else:
                return decoded
    if html_fallback:
        txt = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", html_fallback)
        txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", txt)
        txt = re.sub(r"<[^>]+>", "", txt)
        return html_lib.unescape(txt).strip()
    return ""


def _bounded_imap_candidates(
    imap: imaplib.IMAP4_SSL,
    exists_count: int,
    *,
    limit: int,
    lookback_days: int,
) -> tuple[list[bytes], str]:
    """Return bounded message sequence numbers without ever issuing an unbounded ALL search."""
    since_date = _imap_since_date(lookback_days)
    try:
        typ, data = imap.search(None, "SINCE", since_date)
        if typ == "OK" and data:
            nums = data[0].split() if data[0] else []
            return nums[-limit:], f"SINCE {since_date}"
    except Exception:
        pass
    if exists_count <= 0:
        return [], "empty_mailbox"
    start = max(1, exists_count - max(limit, 1) * 2 + 1)
    nums = [str(i).encode("ascii") for i in range(start, exists_count + 1)][-limit:]
    return nums, f"seq:{start}:{exists_count}"


def _extract_fetch_bytes(msg_data: Any) -> bytes:
    if not msg_data:
        return b""
    for item in msg_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""


def poll_imap_replies(
    pdir: Path,
    *,
    limit: int = 25,
    lookback_days: int = 14,
    claims_only: bool = False,
) -> dict[str, Any]:
    """Poll IMAP INBOX with bounded SINCE search + header peek for replies matching sent issues."""
    profile = load_profile(pdir)
    memory = load_memory(pdir)
    creds = _load_mail_creds()

    sent_msg_ids = {ep.get("message_id") for ep in memory.get("episodes") or [] if ep.get("message_id")}
    subj_prefixes = _collect_subject_prefixes(profile)
    processed = set(memory.get("processed_reply_ids") or [])

    matched_results: list[dict[str, Any]] = []
    scanned = 0
    query_mode = ""

    imap = imaplib.IMAP4_SSL(creds["imap_host"], creds["imap_port"], timeout=20)
    try:
        imap.login(creds["user"], creds["password"])
        sel_typ, sel_data = imap.select("INBOX", readonly=True)
        exists_count = 0
        if sel_typ == "OK" and sel_data and sel_data[0]:
            try:
                exists_count = int(sel_data[0].decode("ascii", errors="ignore").strip())
            except ValueError:
                exists_count = 0

        uids, query_mode = _bounded_imap_candidates(imap, exists_count, limit=limit, lookback_days=lookback_days)
        if not uids:
            return {"status": "ok", "scanned": 0, "matched": 0, "query": query_mode, "results": []}

        for num in reversed(uids):
            scanned += 1
            htyp, hdr_data = imap.fetch(
                num,
                "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES SUBJECT FROM)])",
            )
            raw_hdr = _extract_fetch_bytes(hdr_data) if htyp == "OK" else b""
            if not raw_hdr:
                continue
            hdr_msg = email.message_from_bytes(raw_hdr)
            mid = str(hdr_msg.get("Message-ID") or "").strip()
            if mid and mid in processed:
                continue
            in_reply_to = str(hdr_msg.get("In-Reply-To") or "").strip()
            refs = str(hdr_msg.get("References") or "")
            subj = _decode_mime_header(hdr_msg.get("Subject"))
            sender = _decode_mime_header(hdr_msg.get("From"))

            is_thread_match = bool(
                (in_reply_to and in_reply_to in sent_msg_ids)
                or any(sid in refs for sid in sent_msg_ids)
                or (
                    any(p in subj for p in subj_prefixes)
                    and re.match(r"^(re|回复)\s*[:：]", subj.strip(), re.I)
                )
            )
            if not is_thread_match:
                continue

            ftyp, msg_data = imap.fetch(num, "(BODY.PEEK[])")
            raw_body = _extract_fetch_bytes(msg_data) if ftyp == "OK" else b""
            if not raw_body:
                continue
            msg = email.message_from_bytes(raw_body)
            body = _extract_email_body(msg)

            res = process_feedback(
                pdir,
                sender_email=sender,
                feedback_text=body,
                source_channel="imap_email_reply",
                reply_id=mid or f"imap-{num.decode('ascii', errors='ignore')}",
                subject=subj,
                in_reply_to=in_reply_to,
                references=refs,
                claims_only=claims_only,
            )
            if claims_only and res.get("status") == "skipped_non_claim":
                continue
            matched_results.append(res)
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    return {
        "status": "ok",
        "scanned": scanned,
        "matched": len(matched_results),
        "query": query_mode,
        "results": matched_results,
    }


def test_mail_connection(
    recipient: str,
    *,
    send_test: bool = True,
    lookback_days: int = 7,
) -> dict[str, Any]:
    """Verify domestic SMTP login (+ optional test email) and bounded IMAP SINCE query."""
    creds = _load_mail_creds()
    result: dict[str, Any] = {
        "user": creds["user"],
        "smtp_host": creds["smtp_host"],
        "smtp_port": creds["smtp_port"],
        "smtp_security": creds.get("smtp_security", "ssl"),
        "imap_host": creds["imap_host"],
        "imap_port": creds["imap_port"],
        "source": creds.get("source", ""),
        "smtp_ok": False,
        "imap_ok": False,
    }

    if send_test:
        now_s = now_cst_iso()
        mid = send_owner_notification(
            recipient=recipient,
            subject=f"InsightBot 邮箱连通性验证（{now_s[:16]}）",
            body_text=(
                f"这是一封来自 InsightBot Adaptive Brief 的连通性验证邮件。\n\n"
                f"- 发送时间：{now_s}\n"
                f"- 发信通道：{creds['user']} via {creds['smtp_host']}:{creds['smtp_port']} ({creds.get('smtp_security', 'ssl')})\n"
                f"- 回邮通道：{creds['imap_host']}:{creds['imap_port']}\n"
            ),
            dry_run=False,
        )
        result["smtp_ok"] = True
        result["test_message_id"] = mid
    else:
        ctx = ssl.create_default_context()
        if str(creds.get("smtp_security") or "ssl").lower() == "starttls":
            with smtplib.SMTP(creds["smtp_host"], creds["smtp_port"], timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ctx)
                smtp.ehlo()
                smtp.login(creds["user"], creds["password"])
        else:
            with smtplib.SMTP_SSL(creds["smtp_host"], creds["smtp_port"], timeout=20, context=ctx) as smtp:
                smtp.login(creds["user"], creds["password"])
        result["smtp_ok"] = True

    imap = imaplib.IMAP4_SSL(creds["imap_host"], creds["imap_port"], timeout=20)
    try:
        imap.login(creds["user"], creds["password"])
        sel_typ, sel_data = imap.select("INBOX", readonly=True)
        exists_count = 0
        if sel_typ == "OK" and sel_data and sel_data[0]:
            try:
                exists_count = int(sel_data[0].decode("ascii", errors="ignore").strip())
            except ValueError:
                exists_count = 0
        uids, qmode = _bounded_imap_candidates(imap, exists_count, limit=25, lookback_days=lookback_days)
        result["imap_ok"] = True
        result["imap_inbox_exists"] = exists_count
        result["imap_query"] = qmode
        result["imap_recent_count"] = len(uids)
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    return result
