"""Delivery (static read-only HTML publish + SMTP email) and email-reply light self-learning loop."""

from __future__ import annotations

import base64
import email
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
import html as html_lib
import imaplib
import json
from pathlib import Path
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
from typing import Any
import urllib.request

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

_HUB = Path.home() / "AutomationHub"
if str(_HUB) not in sys.path:
    sys.path.insert(0, str(_HUB))
from lib import llm as dmx_llm  # noqa: E402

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


def publish_evidence_page(html_str: str, token: str | None = None) -> tuple[str, str]:
    """Atomically publish self-contained read-only HTML to Tencent Cloud Nginx static path."""
    cfg = _parse_env(STATUS_PUSH_ENV)
    for req in ("STATUS_PUSH_SSH_HOST", "STATUS_PUSH_SSH_KEY", "STATUS_PUSH_REMOTE_DIR", "STATUS_PUSH_URL"):
        if not cfg.get(req):
            raise RuntimeError(f"Missing {req} in {STATUS_PUSH_ENV}")

    tok = token or secrets.token_urlsafe(12)
    remote_dir = cfg["STATUS_PUSH_REMOTE_DIR"].rstrip("/") + "/briefs"
    filename = f"{tok}.html"
    b64_html = base64.b64encode(html_str.encode("utf-8")).decode("ascii")
    remote_script = (
        "python3 -c \"\n"
        "import base64, json, os, sys, pathlib\n"
        "d = json.load(sys.stdin)\n"
        "root = pathlib.Path(d['dir'])\n"
        "root.mkdir(parents=True, exist_ok=True)\n"
        "tmp = root / (d['name'] + '.tmp')\n"
        "tmp.write_bytes(base64.b64decode(d['html']))\n"
        "os.replace(tmp, root / d['name'])\n"
        "\""
    )
    payload = json.dumps({"dir": remote_dir, "name": filename, "html": b64_html})
    cmd = [
        "/usr/bin/ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=12",
        "-o", "StrictHostKeyChecking=yes",
        "-i", cfg["STATUS_PUSH_SSH_KEY"],
        cfg["STATUS_PUSH_SSH_HOST"],
        remote_script,
    ]
    res = subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"Static publish failed (exit={res.returncode}): {(res.stderr or '')[:200]}")

    public_origin = cfg.get("BRIEF_PUBLIC_ORIGIN", DEFAULT_PUBLIC_ORIGIN).rstrip("/")
    push_path = cfg.get("STATUS_PUSH_PATH", "").strip().rstrip("/")
    if push_path:
        base_url = f"{public_origin}/{push_path.lstrip('/')}"
    else:
        base_url = cfg["STATUS_PUSH_URL"].rstrip("/").replace("http://111.229.166.6", public_origin)
    public_url = f"{base_url}/briefs/{filename}"

    # Verify HTTPS 200 live
    req = urllib.request.Request(public_url, method="HEAD")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Published URL check returned HTTP {resp.status}: {public_url}")
    return public_url, tok


def _load_mail_creds() -> dict[str, Any]:
    if MAILER_ENV.is_file():
        env = _parse_env(MAILER_ENV)
        if env.get("MAILER_USER") and env.get("MAILER_PASSWORD"):
            return {
                "smtp_host": env.get("MAILER_SMTP_HOST", "smtp.gmail.com"),
                "smtp_port": int(env.get("MAILER_SMTP_PORT", "465")),
                "imap_host": env.get("MAILER_IMAP_HOST", "imap.gmail.com"),
                "imap_port": int(env.get("MAILER_IMAP_PORT", "993")),
                "user": env["MAILER_USER"],
                "password": env["MAILER_PASSWORD"],
            }
    env = _parse_env(GMAIL_ENV)
    if not env.get("EXMAIL_USER") or not env.get("EXMAIL_PASSWORD"):
        raise RuntimeError("Mail credentials not found in mailer.env or gmail.env")
    return {
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "imap_host": env.get("EXMAIL_IMAP_HOST", "imap.gmail.com"),
        "imap_port": int(env.get("EXMAIL_IMAP_PORT", "993")),
        "user": env["EXMAIL_USER"],
        "password": env["EXMAIL_PASSWORD"],
    }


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
    """Send dual-part email via SMTP SSL (with optional CC) and return the generated Message-ID."""
    creds = _load_mail_creds()
    msg_id = make_msgid(domain="insightbot.yggbi.local")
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

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(creds["smtp_host"], creds["smtp_port"], timeout=25, context=ctx) as smtp:
        smtp.login(creds["user"], creds["password"])
        smtp.send_message(msg)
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
    )
    memory["episodes"].append(ep.to_dict())
    memory["pending_adjustment_banner"] = ""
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
            "description": "单期最多保留条数（1-5）；若反馈未要求改变，保持原值。",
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


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, enc in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def process_feedback(
    pdir: Path,
    *,
    sender_email: str,
    feedback_text: str,
    source_channel: str = "email_reply",
    reply_id: str = "",
    subject: str = "",
) -> dict[str, Any]:
    """Enforce Sender Policy and reconcile trusted feedback into inspectable Profile Guidelines."""
    profile = load_profile(pdir)
    memory = load_memory(pdir)
    sender_norm = parseaddr(sender_email)[1].strip().lower()
    delivery_cfg = profile.get("delivery") or {}
    trusted = {str(e).strip().lower() for e in (delivery_cfg.get("trusted_editors") or [])}
    team_members = {str(e).strip().lower() for e in (delivery_cfg.get("team_members") or [])}

    clean_text = _strip_quoted_reply(feedback_text)
    if not clean_text:
        return {"status": "ignored_empty", "sender": sender_norm}

    # 3-Tier Feedback Policy:
    #   1) trusted_editors (Owner) -> directly reconciles Profile
    #   2) team_members (Internal team) -> queued in team_suggestions for Owner approval
    #   3) external / client -> quarantined in pending_feedback, NEVER mutates Profile or auto-replies
    if sender_norm in team_members and sender_norm not in trusted:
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

    if sender_norm not in trusted:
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
    profile["procedural"]["max_findings"] = max(1, min(5, int(reconciled["max_findings"])))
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


def poll_imap_replies(pdir: Path, *, limit: int = 25) -> dict[str, Any]:
    """Poll IMAP INBOX for real email replies matching sent issue Message-IDs or subject prefix."""
    profile = load_profile(pdir)
    memory = load_memory(pdir)
    creds = _load_mail_creds()

    sent_msg_ids = {ep.get("message_id") for ep in memory.get("episodes") or [] if ep.get("message_id")}
    subj_prefix = str((profile.get("delivery") or {}).get("subject_prefix") or profile.get("display_name") or "")
    subj_prefix_base = re.sub(r"^【[^】]+】\s*", "", subj_prefix).strip()
    processed = set(memory.get("processed_reply_ids") or [])

    matched_results: list[dict[str, Any]] = []
    scanned = 0

    imap = imaplib.IMAP4_SSL(creds["imap_host"], creds["imap_port"], timeout=15)
    try:
        imap.login(creds["user"], creds["password"])
        imap.select("INBOX", readonly=True)
        typ, data = imap.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return {"status": "ok", "scanned": 0, "matched": 0, "results": []}
        uids = data[0].split()[-limit:]
        for num in reversed(uids):
            scanned += 1
            ftyp, msg_data = imap.fetch(num, "(RFC822)")
            if ftyp != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            mid = str(msg.get("Message-ID") or "").strip()
            if mid and mid in processed:
                continue
            in_reply_to = str(msg.get("In-Reply-To") or "").strip()
            refs = str(msg.get("References") or "")
            subj = _decode_mime_header(msg.get("Subject"))
            sender = _decode_mime_header(msg.get("From"))

            is_thread_match = bool(
                (in_reply_to and in_reply_to in sent_msg_ids)
                or any(sid in refs for sid in sent_msg_ids)
                or (
                    (
                        (subj_prefix and subj_prefix in subj)
                        or (subj_prefix_base and subj_prefix_base in subj)
                    )
                    and re.match(r"^(re|回复)\s*[:：]", subj.strip(), re.I)
                )
            )
            if not is_thread_match:
                continue

            # Extract plain text body
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
                        payload = part.get_payload(decode=True)
                        if payload:
                            body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")

            res = process_feedback(
                pdir,
                sender_email=sender,
                feedback_text=body,
                source_channel="imap_email_reply",
                reply_id=mid or f"imap-{num.decode()}",
                subject=subj,
            )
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
        "results": matched_results,
    }
