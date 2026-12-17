"""Pluggable TaskAdapters unifying RSS Editorial, Adaptive Brief, Social-Fetch MCP, and future external tasks."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import urllib.request
from zoneinfo import ZoneInfo

from ..adaptive_brief import mcp_auth, models as ab_models
from .auth import UserPrincipal, can_control_task, can_run_now, can_view_admin_ops, can_view_task, mask_recipient_summary

TZ = ZoneInfo("Asia/Shanghai")
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
DEFAULT_BOT_DIR = Path("/home/ubuntu/marketing_bot")
DEFAULT_CONTROL_STATE = Path.home() / ".local/state/insightbot-control"


def _now_cst() -> dt.datetime:
    return dt.datetime.now(TZ)


def _parse_cny(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if not val:
        return 0.0
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(val))
    return float(m.group(1)) if m else 0.0


def _atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def _format_days_cn(days: list[int]) -> str:
    if not days or len(days) == 7:
        return "每日"
    if days == [0, 1, 2, 3, 4]:
        return "工作日"
    if days == [5, 6]:
        return "周末"
    return "每" + "、".join(WEEKDAY_CN[d] for d in days if 0 <= d <= 6)


def _compute_rss_next_run(sched: dict[str, Any], enabled: bool, now: dt.datetime) -> str:
    if not enabled:
        return ""
    try:
        hour = int(sched.get("hour", 10))
        minute = int(sched.get("minute", 0))
    except (TypeError, ValueError):
        return ""
    dow = sched.get("day_of_week")
    target_dow: int | None = None
    if dow is not None and str(dow).strip() != "":
        try:
            target_dow = int(dow)
        except (TypeError, ValueError):
            target_dow = None
    for offset in range(0, 15):
        cand_date = now.date() + dt.timedelta(days=offset)
        if target_dow is not None and cand_date.weekday() != target_dow:
            continue
        cand_dt = dt.datetime(cand_date.year, cand_date.month, cand_date.day, hour, minute, tzinfo=TZ)
        if cand_dt > now:
            return cand_dt.strftime("%Y-%m-%d %H:%M CST")
    return ""


AUDIENCE_LABELS: dict[str, str] = {
    "internal": "内部",
    "external": "外部",
    "both": "内外部",
}
LIGHT_LABELS: dict[str, str] = {
    "green": "运行正常",
    "yellow": "待关注 / 已暂停",
    "red": "运行异常",
}


def _normalize_audience(raw: Any, default: str = "internal") -> tuple[str, str]:
    val = str(raw or "").strip().lower()
    if val in AUDIENCE_LABELS:
        return val, AUDIENCE_LABELS[val]
    return default, AUDIENCE_LABELS.get(default, "内部")


def _compute_traffic_light(item: TaskSummary) -> tuple[str, str]:
    """Compute public green/yellow/red signal without exposing internal failure traces."""
    if item.last_status == "failed":
        return "red", "最近运行异常"
    if not item.enabled or item.last_status == "paused":
        return "yellow", "已暂停调度"
    if item.last_status != "verified":
        return "yellow", "待首次运行"
    if item.pending_count > 0:
        return "yellow", "运行正常 · 有待审建议"
    return "green", "运行正常"


@dataclass
class TaskSummary:
    uid: str
    project_key: str
    adapter_type: str
    type_label: str
    name: str
    enabled: bool
    schedule_text: str
    schedule_editable: bool
    schedule_data: dict[str, Any]
    last_status: str  # verified | failed | paused | never
    last_run_at: str
    last_duration_s: float | None
    next_run_at: str
    latest_headline: str
    artifact_url: str
    delivery_summary: str
    pending_count: int = 0
    cost_30d_cny: float | None = None
    last_error: str = ""
    capabilities: list[str] = field(default_factory=list)
    sparkline: list[dict[str, Any]] = field(default_factory=list)
    public_visible: bool = True
    public_summary: str = ""
    audience: str = "internal"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ControlConfig:
    """Resolved runtime paths for all Control Tower adapters (overridable via env or tests)."""

    def __init__(
        self,
        *,
        bot_dir: Path | None = None,
        adaptive_projects_root: Path | None = None,
        external_tasks_dir: Path | None = None,
        mcp_keys_file: Path | None = None,
        mcp_usage_file: Path | None = None,
        mcp_healthz_url: str | None = None,
        adaptive_repo_dir: Path | None = None,
        base_path: str = "/insightbot",
    ) -> None:
        env_bot = os.environ.get("CONTROL_TOWER_BOT_DIR", "").strip()
        self.bot_dir = bot_dir or (Path(env_bot).expanduser() if env_bot else DEFAULT_BOT_DIR)

        env_ab = os.environ.get("CONTROL_TOWER_ADAPTIVE_ROOT", "").strip()
        self.adaptive_projects_root = adaptive_projects_root or (
            Path(env_ab).expanduser() if env_ab else ab_models.DEFAULT_STATE_ROOT
        )

        env_ext = os.environ.get("CONTROL_TOWER_EXTERNAL_DIR", "").strip()
        self.external_tasks_dir = external_tasks_dir or (
            Path(env_ext).expanduser() if env_ext else (DEFAULT_CONTROL_STATE / "external_tasks")
        )

        self.mcp_keys_file = mcp_keys_file or mcp_auth.keys_file_path()
        self.mcp_usage_file = mcp_usage_file or mcp_auth.key_usage_file_path()
        self.mcp_healthz_url = (
            mcp_healthz_url
            or os.environ.get("CONTROL_TOWER_MCP_HEALTHZ", "").strip()
            or "http://127.0.0.1:8765/social-fetch-mcp/healthz"
        )
        env_repo = os.environ.get("CONTROL_TOWER_ADAPTIVE_REPO", "").strip()
        self.adaptive_repo_dir = adaptive_repo_dir or (
            Path(env_repo).expanduser() if env_repo else Path(__file__).resolve().parents[2]
        )
        self.base_path = "/" + base_path.strip("/") if base_path.strip("/") else ""
        self.manual_runs_dir = DEFAULT_CONTROL_STATE / "manual_runs"


# ---------------- Adapter 1: Editorial RSS (`tasks.json`) ----------------


class EditorialRssAdapter:
    adapter_type = "editorial_rss"

    def __init__(self, cfg: ControlConfig) -> None:
        self.cfg = cfg

    def _tasks_path(self) -> Path:
        return self.cfg.bot_dir / "tasks.json"

    def _channels_path(self) -> Path:
        return self.cfg.bot_dir / "channels.json"

    def _runs_path(self) -> Path:
        return self.cfg.bot_dir / "data" / "task_runs.jsonl"

    def _load_tasks_payload(self) -> dict[str, Any]:
        p = self._tasks_path()
        if not p.is_file():
            return {"tasks": {}}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"tasks": {}}
        except Exception:
            return {"tasks": {}}

    def _load_channel_labels(self) -> dict[str, str]:
        p = self._channels_path()
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
        channels = raw.get("channels") if isinstance(raw, dict) and isinstance(raw.get("channels"), dict) else raw
        out: dict[str, str] = {}
        if isinstance(channels, dict):
            for cid, cdef in channels.items():
                if isinstance(cdef, dict):
                    ctype = str(cdef.get("type") or "wecom")
                    cname = str(cdef.get("name") or cid)
                    out[str(cid)] = f"{cname} ({ctype})"
        return out

    def _load_runs(self, task_id: str, limit: int = 10) -> list[dict[str, Any]]:
        p = self._runs_path()
        if not p.is_file():
            return []
        matched: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("task_id") == task_id:
                matched.append(obj)
        matched.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
        return matched[:limit]

    def _screen_url(self, task_id: str) -> str:
        screen_file = self.cfg.bot_dir / "scripts" / "static" / "screen" / f"{task_id}.html"
        if screen_file.is_file():
            return f"{self.cfg.base_path}/app/static/screen/{task_id}.html"
        return ""

    def _run_duration_s(self, r: dict[str, Any]) -> float | None:
        raw = r.get("duration_seconds") if r.get("duration_seconds") is not None else r.get("duration_s")
        if raw is not None:
            try:
                return round(float(raw), 1)
            except (TypeError, ValueError):
                pass
        s_raw, e_raw = str(r.get("started_at") or ""), str(r.get("ended_at") or "")
        if s_raw and e_raw:
            try:
                return round(max(0.0, (dt.datetime.fromisoformat(e_raw) - dt.datetime.fromisoformat(s_raw)).total_seconds()), 1)
            except Exception:
                return None
        return None

    def _load_feed_health_map(self) -> dict[str, dict[str, Any]]:
        p = self.cfg.bot_dir / "data" / "feed_health_cache.json"
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
        out: dict[str, dict[str, Any]] = {}
        cats = raw.get("categories") if isinstance(raw, dict) else None
        if isinstance(cats, dict):
            for items in cats.values():
                if not isinstance(items, list):
                    continue
                for it in items:
                    if isinstance(it, dict) and it.get("url"):
                        out[str(it["url"]).strip()] = {
                            "status": str(it.get("status") or ""),
                            "entry_count": it.get("entry_count"),
                            "error": str(it.get("error") or ""),
                        }
        return out

    def list_tasks(self, now: dt.datetime | None = None) -> list[TaskSummary]:
        cur = now or _now_cst()
        payload = self._load_tasks_payload()
        ch_labels = self._load_channel_labels()
        out: list[TaskSummary] = []

        for tid, tdef in (payload.get("tasks") or {}).items():
            if not isinstance(tdef, dict):
                continue
            enabled = bool(tdef.get("enabled", False))
            sched = tdef.get("schedule") if isinstance(tdef.get("schedule"), dict) else {}
            hour = int(sched.get("hour", 10))
            minute = int(sched.get("minute", 0))
            dow = sched.get("day_of_week")
            days = [int(dow)] if dow is not None and str(dow).strip() != "" else []
            sched_text = f"{_format_days_cn(days)} {hour:02d}:{minute:02d}"

            runs = self._load_runs(tid, limit=14)
            latest = runs[0] if runs else None
            if latest:
                ok = bool(latest.get("ok"))
                last_status = "verified" if ok else "failed"
                last_run_at = str(latest.get("started_at") or "")
                last_duration_s = self._run_duration_s(latest)
                sel = latest.get("selected_count")
                cand = latest.get("candidate_count")
                latest_headline = (
                    f"精选 {sel} 条（候选 {cand} 条）"
                    if sel is not None and cand is not None
                    else ("最近一次运行成功" if ok else "最近一次运行异常")
                )
                last_error = str(latest.get("error") or "")
            else:
                last_status = "paused" if not enabled else "never"
                last_run_at = ""
                last_duration_s = None
                latest_headline = "暂无运行记录"
                last_error = ""

            if not enabled and last_status != "failed":
                last_status = "paused"

            spark = [
                {
                    "label": str(r.get("started_at") or "")[5:10],
                    "value": int(r.get("selected_count") or 0),
                    "secondary": int(r.get("candidate_count") or 0),
                    "status": "verified" if r.get("ok") else "failed",
                }
                for r in reversed(runs[:12])
            ]

            ch_ids = [str(c) for c in (tdef.get("channels") or [])]
            delivery_summary = "、".join(ch_labels.get(c, c) for c in ch_ids) or "未绑定频道"
            pub_cfg = tdef.get("public") if isinstance(tdef.get("public"), dict) else {}
            sec_names = list((tdef.get("sections") or {}).keys()) if isinstance(tdef.get("sections"), dict) else []
            default_summary = (
                f"自动聚合公开行业信源，围绕{'、'.join(sec_names[:4])}筛选高价值动态并推送简报。"
                if sec_names
                else "自动聚合公开行业信源并定时生成营销情报简报。"
            )
            aud_code, _ = _normalize_audience(pub_cfg.get("audience"), default="internal")

            out.append(
                TaskSummary(
                    uid=f"rss:{tid}",
                    project_key=tid,
                    adapter_type=self.adapter_type,
                    type_label="行业日报 (RSS)",
                    name=str(pub_cfg.get("name") or tdef.get("name") or tid),
                    enabled=enabled,
                    schedule_text=sched_text,
                    schedule_editable=True,
                    schedule_data={"hour": hour, "minute": minute, "days_of_week": days},
                    last_status=last_status,
                    last_run_at=last_run_at,
                    last_duration_s=last_duration_s,
                    next_run_at=_compute_rss_next_run(sched, enabled, cur),
                    latest_headline=latest_headline,
                    artifact_url=self._screen_url(tid),
                    delivery_summary=delivery_summary,
                    pending_count=0,
                    cost_30d_cny=None,
                    last_error=last_error,
                    capabilities=["toggle", "schedule", "run_now"],
                    sparkline=spark,
                    public_visible=bool(pub_cfg.get("visible", True)),
                    public_summary=str(pub_cfg.get("summary") or default_summary).strip(),
                    audience=aud_code,
                )
            )
        return out

    def get_detail(self, task_id: str, user: UserPrincipal) -> dict[str, Any] | None:
        payload = self._load_tasks_payload()
        tdef = (payload.get("tasks") or {}).get(task_id)
        if not isinstance(tdef, dict):
            return None
        ch_labels = self._load_channel_labels()
        health_map = self._load_feed_health_map()
        sources = tdef.get("sources") if isinstance(tdef.get("sources"), dict) else {}
        rss_raw = sources.get("rss") if isinstance(sources.get("rss"), list) else []
        rss_entries: list[dict[str, Any]] = []
        for item in rss_raw:
            if isinstance(item, dict):
                raw_url = str(item.get("url") or "").strip()
                clean_url = raw_url.split(" #", 1)[0].strip()
                inline_name = raw_url.split(" #", 1)[1].strip() if " #" in raw_url else ""
                name = str(item.get("name") or inline_name or clean_url).strip()
                hints = [str(h) for h in (item.get("section_hints") or item.get("tags") or []) if str(h).strip()]
                hinfo = health_map.get(clean_url, {})
                rss_entries.append(
                    {
                        "name": name,
                        "url": clean_url,
                        "enabled": bool(item.get("enabled", True)),
                        "section_hints": hints,
                        "health_status": hinfo.get("status", ""),
                        "entry_count": hinfo.get("entry_count"),
                    }
                )
            elif str(item).strip():
                clean_url = str(item).strip().split(" #", 1)[0].strip()
                rss_entries.append(
                    {"name": clean_url, "url": clean_url, "enabled": True, "section_hints": [], "health_status": "", "entry_count": None}
                )

        search_cfg = sources.get("search") if isinstance(sources.get("search"), dict) else (tdef.get("search") if isinstance(tdef.get("search"), dict) else {})
        search_queries: list[dict[str, Any]] = []
        for q in (search_cfg.get("queries") or []):
            if isinstance(q, dict):
                search_queries.append(
                    {
                        "keywords": str(q.get("keywords") or "").strip(),
                        "section_hints": [str(h) for h in (q.get("section_hints") or []) if str(h).strip()],
                        "max_results": q.get("max_results"),
                    }
                )
            elif str(q).strip():
                search_queries.append({"keywords": str(q).strip(), "section_hints": [], "max_results": None})

        sections_raw = tdef.get("sections") if isinstance(tdef.get("sections"), dict) else {}
        sections_full = [
            {
                "name": sname,
                "keywords": [str(k) for k in ((sdata or {}).get("keywords") or []) if str(k).strip()] if isinstance(sdata, dict) else [],
                "source_hints": [str(h) for h in ((sdata or {}).get("source_hints") or []) if str(h).strip()] if isinstance(sdata, dict) else [],
                "max_items": (sdata or {}).get("max_items") if isinstance(sdata, dict) else None,
                "prompt": str((sdata or {}).get("prompt") or "").strip() if isinstance(sdata, dict) else "",
            }
            for sname, sdata in sections_raw.items()
        ]

        runs_raw = self._load_runs(task_id, limit=20)
        is_admin = can_view_admin_ops(user)
        recent_runs = []
        for r in runs_raw:
            ch_res = []
            for cr in (r.get("channel_results") or []):
                if isinstance(cr, dict):
                    cid = str(cr.get("channel_id") or "")
                    ch_res.append(
                        {
                            "channel": ch_labels.get(cid, cid),
                            "ok": bool(cr.get("ok")),
                            "message_count": cr.get("message_count"),
                            "format": str(cr.get("message_format") or ""),
                        }
                    )
            recent_runs.append(
                {
                    "run_id": str(r.get("run_id") or ""),
                    "started_at": str(r.get("started_at") or ""),
                    "ended_at": str(r.get("ended_at") or ""),
                    "status": "verified" if r.get("ok") else "failed",
                    "dry_run": bool(r.get("dry_run")),
                    "duration_s": self._run_duration_s(r),
                    "selected_count": r.get("selected_count"),
                    "candidate_count": r.get("candidate_count"),
                    "channels": ch_res,
                    "error": str(r.get("error") or "") if is_admin else "",
                }
            )

        enabled_rss_names = [e["name"] for e in rss_entries if e["enabled"]]
        return {
            "detail_kind": "editorial_rss",
            "config_sections": [
                {
                    "title": "栏目与内容结构",
                    "items": [f"{s['name']}（关键词 {len(s['keywords'])} 个）" for s in sections_full] or ["未配置栏目"],
                },
                {
                    "title": f"信源概览（启用 RSS {len(enabled_rss_names)} / 共 {len(rss_entries)} 个）",
                    "items": enabled_rss_names[:12] + ([f"… 其余 {len(enabled_rss_names) - 12} 个信源"] if len(enabled_rss_names) > 12 else []),
                },
                {
                    "title": "推送渠道（脱敏）",
                    "items": [ch_labels.get(str(c), str(c)) for c in (tdef.get("channels") or [])] or ["未配置"],
                },
            ],
            "structured": {
                "pipeline": str(tdef.get("pipeline") or "editorial"),
                "pipeline_config": tdef.get("pipeline_config") if isinstance(tdef.get("pipeline_config"), dict) else {},
                "channels": [ch_labels.get(str(c), str(c)) for c in (tdef.get("channels") or [])],
                "screen_url": self._screen_url(task_id),
                "sections": sections_full,
                "rss_sources": rss_entries,
                "rss_stats": {
                    "total": len(rss_entries),
                    "enabled": len(enabled_rss_names),
                    "disabled": len(rss_entries) - len(enabled_rss_names),
                },
                "search": {
                    "enabled": bool(search_cfg.get("enabled", False)),
                    "provider": str(search_cfg.get("provider") or ""),
                    "queries": search_queries,
                },
            },
            "recent_runs": recent_runs,
            "pending_feedback": [],
        }

    def set_enabled(self, task_id: str, enabled: bool) -> tuple[Any, Any]:
        payload = self._load_tasks_payload()
        tasks = payload.get("tasks")
        if not isinstance(tasks, dict) or task_id not in tasks:
            raise KeyError(f"RSS task '{task_id}' not found")
        before = bool(tasks[task_id].get("enabled", False))
        tasks[task_id]["enabled"] = bool(enabled)
        _atomic_write_json(self._tasks_path(), payload)
        return {"enabled": before}, {"enabled": bool(enabled)}

    def update_schedule(self, task_id: str, *, hour: int, minute: int, days_of_week: list[int] | None = None) -> tuple[Any, Any]:
        payload = self._load_tasks_payload()
        tasks = payload.get("tasks")
        if not isinstance(tasks, dict) or task_id not in tasks:
            raise KeyError(f"RSS task '{task_id}' not found")
        sched = dict(tasks[task_id].get("schedule") or {})
        before = dict(sched)
        sched["hour"] = int(hour)
        sched["minute"] = int(minute)
        if days_of_week is not None:
            if len(days_of_week) == 1:
                sched["day_of_week"] = int(days_of_week[0])
            elif len(days_of_week) == 0:
                sched.pop("day_of_week", None)
            else:
                raise ValueError("Editorial RSS scheduler supports either daily (empty) or a single day_of_week")
        tasks[task_id]["schedule"] = sched
        _atomic_write_json(self._tasks_path(), payload)
        return before, sched

    def trigger_run_now(self, task_id: str) -> dict[str, Any]:
        py = self.cfg.bot_dir / ".venv" / "bin" / "python"
        if not py.is_file():
            py = Path(sys.executable)
        self.cfg.manual_runs_dir.mkdir(parents=True, exist_ok=True)
        stamp = _now_cst().strftime("%Y%m%d-%H%M%S")
        log_path = self.cfg.manual_runs_dir / f"rss-{task_id}-{stamp}.log"
        log_fh = log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [str(py), "-m", "insightbot.cli", "--task", task_id],
            cwd=str(self.cfg.bot_dir),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return {"started": True, "pid": proc.pid, "log": str(log_path)}


# ---------------- Adapter 2: Adaptive Brief (`projects/*/profile.yaml`) ----------------


class AdaptiveBriefAdapter:
    adapter_type = "adaptive_brief"

    def __init__(self, cfg: ControlConfig) -> None:
        self.cfg = cfg

    def _project_dirs(self) -> list[Path]:
        root = self.cfg.adaptive_projects_root
        if not root.is_dir():
            return []
        return sorted(p for p in root.iterdir() if p.is_dir() and (p / "profile.yaml").is_file())

    def _compute_30d_cost(self, pdir: Path, now: dt.datetime) -> float:
        issues_dir = pdir / "issues"
        if not issues_dir.is_dir():
            return 0.0
        cutoff = (now.date() - dt.timedelta(days=30)).isoformat()
        total = 0.0
        for log_file in issues_dir.glob("*/run_log.json"):
            try:
                data = json.loads(log_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            gen_date = str(data.get("generated_at") or "")[:10]
            if gen_date and gen_date < cutoff:
                continue
            for cs in data.get("connector_statuses") or []:
                if isinstance(cs, dict):
                    total += _parse_cny(cs.get("est_cost_rmb"))
            llm_meta = data.get("llm_meta") if isinstance(data.get("llm_meta"), dict) else {}
            total += _parse_cny(llm_meta.get("cost"))
        return round(total, 3)

    def _pending_items(self, memory: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for idx, entry in enumerate(memory.get("team_suggestions") or []):
            if isinstance(entry, dict) and entry.get("status", "pending_owner_approval") == "pending_owner_approval":
                items.append({"queue": "team_suggestions", "index": idx, "tag": "内部同事建议", **entry})
        for idx, entry in enumerate(memory.get("pending_feedback") or []):
            if isinstance(entry, dict) and entry.get("status", "pending_human_review") == "pending_human_review":
                items.append({"queue": "pending_feedback", "index": idx, "tag": "外部待审反馈", **entry})
        return items

    def _load_issue_logs_map(self, pdir: Path) -> dict[str, dict[str, Any]]:
        issues_dir = pdir / "issues"
        if not issues_dir.is_dir():
            return {}
        out: dict[str, dict[str, Any]] = {}
        for log_file in issues_dir.glob("*/run_log.json"):
            try:
                data = json.loads(log_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            iid = str(data.get("issue_id") or log_file.parent.name)
            conn_cost = sum(
                _parse_cny(cs.get("est_cost_rmb"))
                for cs in (data.get("connector_statuses") or [])
                if isinstance(cs, dict)
            )
            llm_meta = data.get("llm_meta") if isinstance(data.get("llm_meta"), dict) else {}
            llm_cost = _parse_cny(llm_meta.get("cost"))
            out[iid] = {
                "issue_id": iid,
                "edition": str(data.get("edition") or ""),
                "collection_mode": str(data.get("collection_mode") or ""),
                "generated_at": str(data.get("generated_at") or ""),
                "profile_rev": str(data.get("profile_rev") or ""),
                "total_cost_cny": round(conn_cost + llm_cost, 4),
                "connectors": [
                    {
                        "connector": str(cs.get("connector") or ""),
                        "status": str(cs.get("status") or ""),
                        "facts_count": int(cs.get("facts_count") or 0),
                        "api_calls": int(cs.get("api_calls") or 0),
                        "cost_cny": round(_parse_cny(cs.get("est_cost_rmb")), 4),
                        "note": str(cs.get("note") or ""),
                    }
                    for cs in (data.get("connector_statuses") or [])
                    if isinstance(cs, dict)
                ],
                "llm": {
                    "model": str(llm_meta.get("model") or ""),
                    "elapsed_s": llm_meta.get("elapsed_s"),
                    "prompt_tokens": llm_meta.get("prompt_tokens"),
                    "completion_tokens": llm_meta.get("completion_tokens"),
                    "cost_cny": round(llm_cost, 4),
                },
            }
        return out

    def list_tasks(self, now: dt.datetime | None = None) -> list[TaskSummary]:
        cur = now or _now_cst()
        today_str = cur.date().isoformat()
        out: list[TaskSummary] = []

        for pdir in self._project_dirs():
            pid = pdir.name
            try:
                profile = ab_models.load_profile(pdir)
            except Exception:
                continue
            memory = ab_models.load_memory(pdir)
            sched = ab_models.parse_schedule_config(profile)
            receipt_path = pdir / "receipts" / "latest.json"
            receipt: dict[str, Any] = {}
            if receipt_path.is_file():
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                except Exception:
                    receipt = {}

            episodes = memory.get("episodes") or []
            last_ep = episodes[-1] if episodes else {}
            ran_today = receipt.get("date") == today_str and receipt.get("status") == "verified"

            if receipt:
                raw_st = str(receipt.get("status") or "")
                last_status = "verified" if raw_st == "verified" else ("failed" if raw_st == "failed" else "never")
                last_run_at = str(receipt.get("started_at") or receipt.get("date") or "")
                last_error = str(receipt.get("error") or "")
                latest_headline = str(receipt.get("subject") or last_ep.get("subject") or "")
                artifact_url = str(receipt.get("evidence_url") or last_ep.get("evidence_url") or "")
                last_duration_s: float | None = None
                try:
                    s_t = dt.datetime.fromisoformat(str(receipt.get("started_at") or ""))
                    e_t = dt.datetime.fromisoformat(str(receipt.get("finished_at") or ""))
                    last_duration_s = round((e_t - s_t).total_seconds(), 1)
                except Exception:
                    last_duration_s = None
            elif last_ep:
                last_status = "verified"
                last_run_at = str(last_ep.get("date") or "")
                last_error = ""
                latest_headline = str(last_ep.get("subject") or "")
                artifact_url = str(last_ep.get("evidence_url") or "")
                last_duration_s = None
            else:
                last_status = "never"
                last_run_at = ""
                last_error = ""
                latest_headline = "暂无已发期次"
                artifact_url = ""
                last_duration_s = None

            if not sched["enabled"] and last_status != "failed":
                last_status = "paused"

            editions_map = profile.get("editions") if isinstance(profile.get("editions"), dict) else {}
            hint_parts: list[str] = []
            if sched["monthly_first_monday_edition"]:
                fm_key = sched["monthly_first_monday_edition"]
                fm_cfg = editions_map.get(fm_key) if isinstance(editions_map.get(fm_key), dict) else {}
                fm_label = str(fm_cfg.get("edition_title") or "小红书专题").strip()
                hint_parts.append(f"每月首周一{fm_label}")
            for rule in sched.get("nth_weekday_overrides") or []:
                wd = int(rule.get("weekday", 0))
                nth_list = [str(n) for n in (rule.get("nth") or [])]
                ed_key = str(rule.get("edition") or "").strip()
                ed_cfg = editions_map.get(ed_key) if isinstance(editions_map.get(ed_key), dict) else {}
                ed_label = str(ed_cfg.get("edition_title") or ed_key).strip()
                wd_cn = WEEKDAY_CN[wd] if 0 <= wd <= 6 else f"周{wd + 1}"
                if nth_list and ed_label:
                    hint_parts.append(f"第{'、'.join(nth_list)}周{wd_cn}{ed_label}")
            ed_hint = f"（{'；'.join(hint_parts)}）" if hint_parts else ""
            sched_text = f"{_format_days_cn(sched['days_of_week'])} {sched['hour']:02d}:{sched['minute']:02d}{ed_hint}"
            delivery_cfg = profile.get("delivery") or {}
            pub_cfg = profile.get("public") if isinstance(profile.get("public"), dict) else {}
            sem_cfg = profile.get("semantic") if isinstance(profile.get("semantic"), dict) else {}
            proc_sections = [
                str(s.get("name") or "").strip()
                for s in ((profile.get("procedural") or {}).get("sections") or [])
                if isinstance(s, dict) and str(s.get("name") or "").strip()
            ]
            if proc_sections:
                clean_secs = [re.sub(r"^[^\w\u4e00-\u9fff]+", "", s).strip() for s in proc_sections]
                default_summary = f"围绕{'、'.join(clean_secs[:3])}持续追踪公开动态与精选播客洞察。"
            else:
                mkt = str(sem_cfg.get("market") or "").strip()
                default_summary = f"面向{mkt}的自适应策略情报与竞品动向追踪。" if mkt else "客户专属自适应策略情报简报。"
            aud_code, _ = _normalize_audience(pub_cfg.get("audience"), default="internal")
            pending = self._pending_items(memory)
            spark = [
                {
                    "label": str(ep.get("date") or "")[5:10],
                    "value": len(ep.get("covered_topics") or []) or 1,
                    "secondary": len(ep.get("cited_urls") or []),
                    "status": "verified",
                }
                for ep in episodes[-12:]
            ]

            out.append(
                TaskSummary(
                    uid=f"adaptive:{pid}",
                    project_key=pid,
                    adapter_type=self.adapter_type,
                    type_label="客户自适应简报",
                    name=str(pub_cfg.get("name") or profile.get("display_name") or pid),
                    enabled=sched["enabled"],
                    schedule_text=sched_text,
                    schedule_editable=True,
                    schedule_data={
                        "hour": sched["hour"],
                        "minute": sched["minute"],
                        "days_of_week": sched["days_of_week"],
                        "monthly_first_monday_edition": sched["monthly_first_monday_edition"],
                        "nth_weekday_overrides": sched.get("nth_weekday_overrides") or [],
                    },
                    last_status=last_status,
                    last_run_at=last_run_at,
                    last_duration_s=last_duration_s,
                    next_run_at=ab_models.compute_next_run(profile, now=cur, already_ran_today=ran_today),
                    latest_headline=latest_headline,
                    artifact_url=artifact_url,
                    delivery_summary=mask_recipient_summary(
                        str(delivery_cfg.get("recipient") or ""),
                        delivery_cfg.get("cc") if isinstance(delivery_cfg.get("cc"), list) else [],
                    ),
                    pending_count=len(pending),
                    cost_30d_cny=self._compute_30d_cost(pdir, cur),
                    last_error=last_error,
                    capabilities=["toggle", "schedule", "feedback_triage", "run_now"],
                    sparkline=spark,
                    public_visible=bool(pub_cfg.get("visible", True)),
                    public_summary=str(pub_cfg.get("summary") or default_summary).strip(),
                    audience=aud_code,
                )
            )
        return out

    def get_detail(self, project_id: str, user: UserPrincipal) -> dict[str, Any] | None:
        pdir = self.cfg.adaptive_projects_root / project_id
        if not (pdir / "profile.yaml").is_file():
            return None
        profile = ab_models.load_profile(pdir)
        memory = ab_models.load_memory(pdir)
        sem = profile.get("semantic") or {}
        proc = profile.get("procedural") or {}
        editions = profile.get("editions") if isinstance(profile.get("editions"), dict) else {}
        connectors_raw = profile.get("connectors") if isinstance(profile.get("connectors"), dict) else {}
        collection_raw = profile.get("collection") if isinstance(profile.get("collection"), dict) else {}
        delivery_cfg = profile.get("delivery") or {}
        issue_logs = self._load_issue_logs_map(pdir)

        ed_lines: list[str] = []
        editions_full: list[dict[str, Any]] = []
        for ed_key, ed_val in editions.items():
            if not isinstance(ed_val, dict):
                continue
            title = str(ed_val.get("edition_title") or ed_key)
            conns = [str(c) for c in (ed_val.get("connectors_only") or []) if str(c).strip()]
            ed_lines.append(f"{title}（{ed_key}）：信源 [{', '.join(conns) or '默认连接器'}]")
            editions_full.append(
                {
                    "key": ed_key,
                    "title": title,
                    "subject_prefix": str(ed_val.get("subject_prefix") or ""),
                    "window_label": str(ed_val.get("window_label") or ""),
                    "collection_mode": str(ed_val.get("collection_mode") or collection_raw.get("mode") or "local"),
                    "connectors_only": conns,
                    "edition_focus": str(ed_val.get("edition_focus") or ""),
                }
            )

        connectors_full: list[dict[str, Any]] = []
        for cname, ccfg in connectors_raw.items():
            if not isinstance(ccfg, dict):
                continue
            raw_feeds = ccfg.get("feeds") if isinstance(ccfg.get("feeds"), list) else []
            feeds_list = [
                {
                    "name": str(f.get("name") or f.get("url") or "").strip(),
                    "url": str(f.get("url") or "").strip(),
                    "kind": str(f.get("kind") or "rss"),
                    "enabled": bool(f.get("enabled", True)),
                    "keywords": [str(k) for k in (f.get("keywords") or []) if str(k).strip()],
                }
                if isinstance(f, dict)
                else {"name": str(f), "url": str(f), "kind": "rss", "enabled": True, "keywords": []}
                for f in raw_feeds
            ]
            connectors_full.append(
                {
                    "name": cname,
                    "enabled_default": bool(ccfg.get("enabled", False)),
                    "queries": [str(q) for q in (ccfg.get("queries") or []) if str(q).strip()],
                    "keywords": [str(k) for k in (ccfg.get("keywords") or []) if str(k).strip()],
                    "feeds": feeds_list,
                    "limits": {
                        k: v
                        for k, v in ccfg.items()
                        if k in ("max_queries", "max_fetches", "max_search_calls", "max_detail_calls", "max_comment_calls", "time_filter", "max_budget", "max_items_per_feed", "max_age_days")
                    },
                }
            )

        guidelines_full = [
            {
                "id": str(g.get("id") or "-"),
                "rule": str(g.get("rule") or ""),
                "source": str(g.get("source") or ""),
                "updated_at": str(g.get("updated_at") or ""),
            }
            for g in (proc.get("guidelines") or [])
            if isinstance(g, dict) and g.get("rule")
        ]
        guidelines = [f"[{g['id']}] {g['rule']}" for g in guidelines_full]

        is_admin = can_view_admin_ops(user)
        can_ctrl = can_control_task(user, f"adaptive:{project_id}", project_id)
        if is_admin:
            cc_list = [str(c) for c in (delivery_cfg.get("cc") or []) if str(c).strip()]
            delivery_items = [
                f"主送：{delivery_cfg.get('recipient') or '未配置'}",
                f"抄送：{', '.join(cc_list) if cc_list else '无'}",
            ]
            delivery_structured: dict[str, Any] = {
                "masked": False,
                "recipient": str(delivery_cfg.get("recipient") or ""),
                "cc": cc_list,
                "trusted_editors": [str(x) for x in (delivery_cfg.get("trusted_editors") or [])],
                "team_members": [str(x) for x in (delivery_cfg.get("team_members") or [])],
                "subject_prefix": str(delivery_cfg.get("subject_prefix") or ""),
                "window_label": str(delivery_cfg.get("window_label") or ""),
                "publish_readonly_web": bool(delivery_cfg.get("publish_readonly_web", True)),
            }
        else:
            masked_summary = mask_recipient_summary(str(delivery_cfg.get("recipient") or ""), delivery_cfg.get("cc"))
            delivery_items = [f"投递范围：{masked_summary}"]
            delivery_structured = {
                "masked": True,
                "summary": masked_summary,
                "subject_prefix": str(delivery_cfg.get("subject_prefix") or ""),
                "window_label": str(delivery_cfg.get("window_label") or ""),
                "publish_readonly_web": bool(delivery_cfg.get("publish_readonly_web", True)),
            }

        episodes = list(reversed((memory.get("episodes") or [])[-20:]))
        recent_runs = []
        for ep in episodes:
            iid = str(ep.get("issue_id") or "")
            ilog = issue_logs.get(iid)
            run_item: dict[str, Any] = {
                "issue_id": iid,
                "started_at": str(ep.get("date") or ""),
                "status": "verified",
                "edition": str(ep.get("edition") or (ilog or {}).get("edition") or ""),
                "subject": str(ep.get("subject") or ""),
                "artifact_url": str(ep.get("evidence_url") or ""),
                "topics": ep.get("covered_topics") or [],
                "cited_count": len(ep.get("cited_urls") or []),
                "adjustment_applied": str(ep.get("adjustment_applied") or ""),
            }
            if is_admin and ilog:
                run_item["cost_cny"] = ilog["total_cost_cny"]
                run_item["llm"] = ilog["llm"]
                run_item["connectors"] = ilog["connectors"]
                run_item["collection_mode"] = ilog["collection_mode"]
            recent_runs.append(run_item)

        pending_fb = self._pending_items(memory) if can_ctrl else []
        feedback_history = (
            [
                {
                    "applied_at": str(f.get("applied_at") or ""),
                    "sender": str(f.get("sender") or ""),
                    "from_rev": str(f.get("from_rev") or ""),
                    "to_rev": str(f.get("to_rev") or ""),
                    "change_summary": str(f.get("change_summary") or ""),
                    "retired_guidelines": f.get("retired_guidelines") or [],
                }
                for f in reversed((memory.get("feedback_log") or [])[-12:])
                if isinstance(f, dict)
            ]
            if is_admin
            else []
        )
        revisions_dir = pdir / "revisions"
        revisions = (
            sorted((f.stem for f in revisions_dir.glob("*.yaml")), reverse=True)[:15]
            if (is_admin and revisions_dir.is_dir())
            else []
        )

        mcp_cfg = collection_raw.get("mcp") if isinstance(collection_raw.get("mcp"), dict) else {}
        collection_view = {
            "default_mode": str(collection_raw.get("mode") or "local"),
            "mcp_url": str(mcp_cfg.get("url") or "") if is_admin else "",
            "mcp_per_connector_budget": mcp_cfg.get("per_connector_max_budget") if is_admin else None,
        }

        return {
            "detail_kind": "adaptive_brief",
            "config_sections": [
                {
                    "title": "项目定位与竞品范围",
                    "items": [
                        f"市场：{sem.get('market') or '—'}",
                        f"阶段：{sem.get('stage') or '—'}",
                        f"关注竞品：{'、'.join(sem.get('competitors') or []) or '—'}",
                    ],
                },
                {
                    "title": "档位与采集策略（只读，修改请交 Agent）",
                    "items": ed_lines or ["单档位默认采集"],
                },
                {
                    "title": f"当前生效编辑准则（共 {len(guidelines)} 条）",
                    "items": guidelines or ["默认准则"],
                },
                {
                    "title": "投递设置",
                    "items": delivery_items,
                },
            ],
            "structured": {
                "profile_rev": ab_models.current_profile_rev(profile) if is_admin else "",
                "updated_at": str(profile.get("updated_at") or ""),
                "semantic": {
                    "brand": str(sem.get("brand") or ""),
                    "market": str(sem.get("market") or ""),
                    "stage": str(sem.get("stage") or ""),
                    "competitors": [str(c) for c in (sem.get("competitors") or [])],
                    "core_questions": [str(q) for q in (sem.get("core_questions") or [])],
                    "boundaries": [str(b) for b in (sem.get("boundaries") or [])],
                },
                "procedural": {
                    "max_findings": int(proc.get("max_findings", 2)),
                    "tone": str(proc.get("tone") or ""),
                    "sections": [
                        {
                            "name": str(s.get("name") or ""),
                            "max_items": int(s.get("max_items", 2)),
                            "focus": str(s.get("focus") or ""),
                        }
                        for s in (proc.get("sections") or [])
                        if isinstance(s, dict) and s.get("name")
                    ],
                    "guidelines": guidelines_full,
                },
                "editions": editions_full,
                "connectors": connectors_full,
                "collection": collection_view,
                "delivery": delivery_structured,
                "feedback_log": feedback_history,
                "revisions": revisions,
            },
            "recent_runs": recent_runs,
            "pending_feedback": pending_fb,
        }

    def set_enabled(self, project_id: str, enabled: bool) -> tuple[Any, Any]:
        pdir = self.cfg.adaptive_projects_root / project_id
        profile = ab_models.load_profile(pdir)
        sched = profile.setdefault("schedule", {})
        before = bool(sched.get("enabled", True))
        sched["enabled"] = bool(enabled)
        profile["profile_rev"] = ab_models.next_profile_rev(profile)
        profile["updated_at"] = ab_models.now_cst_iso()
        ab_models.save_profile(pdir, profile, snapshot=True)
        return {"enabled": before}, {"enabled": bool(enabled)}

    def update_schedule(
        self,
        project_id: str,
        *,
        hour: int,
        minute: int,
        days_of_week: list[int] | None = None,
        monthly_first_monday_edition: str | None = None,
    ) -> tuple[Any, Any]:
        pdir = self.cfg.adaptive_projects_root / project_id
        profile = ab_models.load_profile(pdir)
        sched = profile.setdefault("schedule", {})
        before = ab_models.parse_schedule_config(profile)
        sched["hour"] = int(hour)
        sched["minute"] = int(minute)
        if days_of_week is not None:
            sched["days_of_week"] = sorted({int(d) for d in days_of_week if 0 <= int(d) <= 6})
        if monthly_first_monday_edition is not None:
            ed_val = str(monthly_first_monday_edition).strip()
            if ed_val:
                editions = profile.get("editions") or {}
                if ed_val not in editions:
                    raise ValueError(f"Unknown edition {ed_val!r}")
                sched["monthly_first_monday_edition"] = ed_val
            else:
                sched.pop("monthly_first_monday_edition", None)
        profile["profile_rev"] = ab_models.next_profile_rev(profile)
        profile["updated_at"] = ab_models.now_cst_iso()
        ab_models.save_profile(pdir, profile, snapshot=True)
        after = ab_models.parse_schedule_config(profile)
        return before, after

    def triage_feedback(self, project_id: str, *, queue: str, index: int, decision: str) -> tuple[Any, Any]:
        if queue not in ("team_suggestions", "pending_feedback"):
            raise ValueError(f"Unsupported feedback queue: {queue!r}")
        if decision not in ("reviewed", "dismissed"):
            raise ValueError(f"Unsupported decision: {decision!r}")
        pdir = self.cfg.adaptive_projects_root / project_id
        memory = ab_models.load_memory(pdir)
        pool = memory.get(queue) or []
        if index < 0 or index >= len(pool) or not isinstance(pool[index], dict):
            raise IndexError(f"Feedback item {queue}[{index}] not found")
        before = dict(pool[index])
        pool[index]["status"] = decision
        pool[index]["triaged_at"] = ab_models.now_cst_iso()
        ab_models.save_memory(pdir, memory)
        return {"status": before.get("status")}, {"status": decision}

    def trigger_run_now(self, project_id: str) -> dict[str, Any]:
        script = self.cfg.adaptive_repo_dir / "scripts" / "adaptive-brief-run"
        self.cfg.manual_runs_dir.mkdir(parents=True, exist_ok=True)
        stamp = _now_cst().strftime("%Y%m%d-%H%M%S")
        log_path = self.cfg.manual_runs_dir / f"adaptive-{project_id}-{stamp}.log"
        log_fh = log_path.open("w", encoding="utf-8")
        cmd = (
            [str(script), "--project", project_id, "--edition", "auto", "--force"]
            if script.is_file()
            else [sys.executable, "-m", "insightbot.adaptive_brief", "run-scheduled", "--project", project_id, "--edition", "auto", "--force"]
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.cfg.adaptive_repo_dir),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return {"started": True, "pid": proc.pid, "log": str(log_path)}


# ---------------- Adapter 3: Social-Fetch MCP Budget Monitor ----------------


class SocialFetchMcpAdapter:
    """Admin-only observability and per-key budget kill switch for social-fetch-mcp."""

    def __init__(self, cfg: ControlConfig) -> None:
        self.cfg = cfg

    def get_summary(self, now: dt.datetime | None = None) -> dict[str, Any]:
        cur = now or _now_cst()
        today_str = cur.date().isoformat()
        cutoff_30d = (cur.date() - dt.timedelta(days=30)).isoformat()

        health_ok = False
        health_detail = ""
        try:
            with urllib.request.urlopen(urllib.request.Request(self.cfg.mcp_healthz_url), timeout=2) as resp:
                health_ok = resp.status == 200
                health_detail = resp.read().decode("utf-8", errors="replace")[:120]
        except Exception as exc:
            health_detail = f"{type(exc).__name__}: {exc}"

        spend_today: dict[str, float] = {}
        spend_30d: dict[str, float] = {}
        calls_30d: dict[str, int] = {}
        if self.cfg.mcp_usage_file.is_file():
            for line in self.cfg.mcp_usage_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                kid = str(rec.get("key_id") or "")
                d = str(rec.get("date") or rec.get("ts") or "")[:10]
                cost = float(rec.get("actual_cost_cny") if rec.get("actual_cost_cny") is not None else (rec.get("est_cost_cny") or 0.0))
                if d >= cutoff_30d:
                    spend_30d[kid] = round(spend_30d.get(kid, 0.0) + cost, 4)
                    calls_30d[kid] = calls_30d.get(kid, 0) + 1
                if d == today_str:
                    spend_today[kid] = round(spend_today.get(kid, 0.0) + cost, 4)

        keys_view: list[dict[str, Any]] = []
        for rec in mcp_auth.load_key_records(self.cfg.mcp_keys_file):
            kid = str(rec.get("key_id") or "unnamed")
            keys_view.append(
                {
                    "key_id": kid,
                    "role": str(rec.get("role") or "user"),
                    "enabled": bool(rec.get("enabled", True)),
                    "daily_budget_cny": float(rec.get("daily_budget_cny", 0.0)),
                    "per_call_max_budget_cny": float(rec.get("per_call_max_budget_cny", 0.0)),
                    "spend_today_cny": spend_today.get(kid, 0.0),
                    "spend_30d_cny": spend_30d.get(kid, 0.0),
                    "calls_30d": calls_30d.get(kid, 0),
                }
            )

        return {
            "health_ok": health_ok,
            "health_detail": health_detail,
            "total_spend_30d_cny": round(sum(spend_30d.values()), 3),
            "keys": keys_view,
        }

    def toggle_key(self, key_id: str, enabled: bool) -> tuple[Any, Any]:
        p = self.cfg.mcp_keys_file
        if not p.is_file():
            raise KeyError(f"MCP keys file not found: {p}")
        data = json.loads(p.read_text(encoding="utf-8"))
        keys = data.get("keys")
        if not isinstance(keys, list):
            raise KeyError(f"Key '{key_id}' not found")
        for rec in keys:
            if isinstance(rec, dict) and str(rec.get("key_id") or "") == key_id:
                before = bool(rec.get("enabled", True))
                rec["enabled"] = bool(enabled)
                _atomic_write_json(p, data, mode=0o600)
                return {"enabled": before}, {"enabled": bool(enabled)}
        raise KeyError(f"MCP key '{key_id}' not found")


# ---------------- Adapter 4: Generic External Tasks (Future-proof drop-in) ----------------


class GenericReceiptAdapter:
    """Auto-discovers any future automation writing a standard JSON manifest under external_tasks/*.json."""

    adapter_type = "external"

    def __init__(self, cfg: ControlConfig) -> None:
        self.cfg = cfg

    def _files(self) -> list[Path]:
        d = self.cfg.external_tasks_dir
        if not d.is_dir():
            return []
        return sorted(p for p in d.glob("*.json") if p.is_file())

    def list_tasks(self, now: dt.datetime | None = None) -> list[TaskSummary]:
        _ = now
        out: list[TaskSummary] = []
        for path in self._files():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            tid = str(raw.get("task_id") or path.stem).strip()
            enabled = bool(raw.get("enabled", True))
            st = str(raw.get("last_status") or ("paused" if not enabled else "never"))
            aud_code, _ = _normalize_audience(raw.get("audience"), default="internal")
            out.append(
                TaskSummary(
                    uid=f"external:{tid}",
                    project_key=tid,
                    adapter_type=self.adapter_type,
                    type_label=str(raw.get("type_label") or "扩展自动化任务"),
                    name=str(raw.get("name") or tid),
                    enabled=enabled,
                    schedule_text=str(raw.get("schedule_text") or "自定义调度"),
                    schedule_editable=False,
                    schedule_data={},
                    last_status=st,
                    last_run_at=str(raw.get("last_run_at") or ""),
                    last_duration_s=raw.get("last_duration_s"),
                    next_run_at=str(raw.get("next_run_at") or ""),
                    latest_headline=str(raw.get("latest_headline") or ""),
                    artifact_url=str(raw.get("artifact_url") or ""),
                    delivery_summary=str(raw.get("delivery_summary") or "外部任务"),
                    pending_count=int(raw.get("pending_count") or 0),
                    cost_30d_cny=_parse_cny(raw.get("cost_30d_cny")) if raw.get("cost_30d_cny") is not None else None,
                    last_error=str(raw.get("last_error") or ""),
                    capabilities=[],
                    public_visible=bool(raw.get("public_visible", True)),
                    public_summary=str(raw.get("public_summary") or raw.get("summary") or "外部扩展自动化洞察任务。").strip(),
                    audience=aud_code,
                )
            )
        return out

    def get_detail(self, task_id: str, user: UserPrincipal) -> dict[str, Any] | None:
        p = self.cfg.external_tasks_dir / f"{task_id}.json"
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        is_admin = can_view_admin_ops(user)
        sections = raw.get("config_sections") if isinstance(raw.get("config_sections"), list) else []
        runs = raw.get("recent_runs") if isinstance(raw.get("recent_runs"), list) else []
        if not is_admin:
            runs = [{k: v for k, v in r.items() if k != "error"} for r in runs if isinstance(r, dict)]
        return {
            "config_sections": sections or [{"title": "任务摘要", "items": [str(raw.get("summary") or "只读外部任务")]}],
            "recent_runs": runs[:10],
            "pending_feedback": [],
        }


# ---------------- Unified Registry & Role Sanitization ----------------


class ControlRegistry:
    """Aggregates all adapters behind a single role-filtered, sanitized Control Plane facade."""

    def __init__(self, cfg: ControlConfig) -> None:
        self.cfg = cfg
        self.rss = EditorialRssAdapter(cfg)
        self.adaptive = AdaptiveBriefAdapter(cfg)
        self.mcp = SocialFetchMcpAdapter(cfg)
        self.external = GenericReceiptAdapter(cfg)

    def all_summaries(self, now: dt.datetime | None = None) -> list[TaskSummary]:
        return (
            self.adaptive.list_tasks(now)
            + self.rss.list_tasks(now)
            + self.external.list_tasks(now)
        )

    def find_summary(self, uid: str, now: dt.datetime | None = None) -> TaskSummary | None:
        for item in self.all_summaries(now):
            if item.uid == uid:
                return item
        return None

    def sanitize_summary(self, user: UserPrincipal, item: TaskSummary) -> dict[str, Any]:
        d = item.to_dict()
        is_admin = can_view_admin_ops(user)
        can_ctrl = can_control_task(user, item.uid, item.project_key)
        allowed_caps: list[str] = []
        if can_ctrl:
            for c in item.capabilities:
                if c == "run_now" and not can_run_now(user):
                    continue
                allowed_caps.append(c)
        d["capabilities"] = allowed_caps
        d["can_control"] = can_ctrl
        if not is_admin:
            d["cost_30d_cny"] = None
            d["last_error"] = ""
            if not can_ctrl:
                d["pending_count"] = 0
        return d

    def list_public_summary(self, now: dt.datetime | None = None) -> dict[str, Any]:
        """Strictly sanitized public portfolio summary (no emails, costs, errors, private URLs, or internal configs)."""
        items: list[dict[str, Any]] = []
        counts = {"total": 0, "green": 0, "yellow": 0, "red": 0}
        for task in self.all_summaries(now):
            if not task.public_visible:
                continue
            light, light_label = _compute_traffic_light(task)
            aud_code, aud_label = _normalize_audience(task.audience)
            counts["total"] += 1
            counts[light] += 1
            items.append(
                {
                    "name": task.name,
                    "type_label": task.type_label,
                    "summary": task.public_summary,
                    "audience": aud_code,
                    "audience_label": aud_label,
                    "traffic_light": light,
                    "light_label": light_label,
                    "schedule_text": task.schedule_text,
                }
            )
        overall = "red" if counts["red"] > 0 else ("yellow" if counts["yellow"] > 0 else "green")
        return {
            "overall_light": overall,
            "counts": counts,
            "tasks": items,
        }

    def list_for_user(self, user: UserPrincipal, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        return [
            self.sanitize_summary(user, item)
            for item in self.all_summaries(now)
            if can_view_task(user, item.uid, item.project_key)
        ]

    def get_detail_for_user(self, uid: str, user: UserPrincipal) -> dict[str, Any] | None:
        summary = self.find_summary(uid)
        if summary is None or not can_view_task(user, summary.uid, summary.project_key):
            return None
        prefix, _, key = uid.partition(":")
        if prefix == "rss":
            detail = self.rss.get_detail(key, user)
        elif prefix == "adaptive":
            detail = self.adaptive.get_detail(key, user)
        elif prefix == "external":
            detail = self.external.get_detail(key, user)
        else:
            detail = None
        if detail is None:
            return None
        return {
            "summary": self.sanitize_summary(user, summary),
            **detail,
        }
