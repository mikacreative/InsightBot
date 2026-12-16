"""Unit tests for InsightBot Control Tower (auth, role/project isolation, zero-sudo adapters, dispatcher)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from insightbot.adaptive_brief import models as ab_models
from insightbot.adaptive_brief import runner as ab_runner
from insightbot.control_tower.adapters import ControlConfig
from insightbot.control_tower.app import create_app
from insightbot.control_tower.auth import AuditLogger, LoginRateLimiter, SessionManager, UserStore

TZ = ZoneInfo("Asia/Shanghai")
CSRF = {"X-Control-Tower-CSRF": "1"}


def _seed_workspace(tmp_path: Path) -> tuple[ControlConfig, UserStore, SessionManager, AuditLogger]:
    # 1. Seed RSS bot_dir
    bot_dir = tmp_path / "marketing_bot"
    (bot_dir / "data").mkdir(parents=True)
    (bot_dir / "scripts" / "static" / "screen").mkdir(parents=True)
    (bot_dir / "scripts" / "static" / "screen" / "Daily_brief.html").write_text("<html>tv</html>", encoding="utf-8")
    (bot_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "Daily_brief": {
                        "name": "每日营销简报",
                        "enabled": True,
                        "schedule": {"hour": 10, "minute": 0},
                        "channels": ["wecom_main"],
                        "sources": {"rss": [{"name": "36氪", "url": "https://36kr.com/feed", "enabled": True}]},
                        "sections": {"💡 营销行业": {"keywords": ["品牌", "campaign"], "max_items": 5}},
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (bot_dir / "channels.json").write_text(
        json.dumps(
            {
                "channels": {
                    "wecom_main": {
                        "name": "公司企微推送",
                        "type": "wecom",
                        "secret": "SUPER_SECRET_NEVER_EXPOSE",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (bot_dir / "data" / "task_runs.jsonl").write_text(
        json.dumps(
            {
                "task_id": "Daily_brief",
                "started_at": "2026-12-15T10:00:01+08:00",
                "ok": True,
                "dry_run": False,
                "duration_seconds": 18.4,
                "selected_count": 9,
                "candidate_count": 42,
                "error": "",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Seed Adaptive Brief project (sunlife)
    ab_root = tmp_path / "adaptive_projects"
    pdir = ab_root / "sunlife"
    ab_models.save_profile(
        pdir,
        {
            "project_id": "sunlife",
            "display_name": "Sun Life 香港永明金融",
            "profile_rev": "20261214-01",
            "default_edition": "daily",
            "schedule": {
                "enabled": True,
                "hour": 10,
                "minute": 30,
                "days_of_week": [],
                "default_edition": "daily",
                "monthly_first_monday_edition": "monthly_xhs",
            },
            "semantic": {"brand": "Sun Life", "market": "HK/MCV", "stage": "2027", "competitors": ["AIA", "保诚"]},
            "procedural": {
                "max_findings": 2,
                "guidelines": [{"id": "G6", "rule": "覆盖内地营销视角", "updated_at": "2026-12-02"}],
            },
            "editions": {
                "daily": {"edition_title": "市场与策略简报", "connectors_only": ["web_search"]},
                "monthly_xhs": {"edition_title": "小红书月度专题", "connectors_only": ["web_search", "justone_xhs"]},
            },
            "delivery": {
                "recipient": "mika.wang@yggbi.com",
                "cc": ["annie@yggbi.com", "tina@yggbi.com"],
            },
        },
        snapshot=False,
    )
    mem = ab_models.load_memory(pdir)
    mem["episodes"].append(
        {
            "issue_id": "20261215-r13",
            "date": "2026-12-15",
            "edition": "daily",
            "subject": "Sun Life · 市场与策略简报｜测试观点",
            "evidence_url": "https://mika.wang/ops-test/briefs/sunlife-1.html",
            "covered_topics": ["观点一"],
        }
    )
    mem["team_suggestions"].append(
        {
            "received_at": "2026-12-15T11:00:00+08:00",
            "sender": "annie@yggbi.com",
            "text": "建议增加高净值教育金视角",
            "status": "pending_owner_approval",
        }
    )
    ab_models.save_memory(pdir, mem)
    (pdir / "receipts").mkdir(parents=True)
    (pdir / "receipts" / "latest.json").write_text(
        json.dumps(
            {
                "project_id": "sunlife",
                "edition": "daily",
                "date": "2026-12-15",
                "started_at": "2026-12-15T10:30:00+08:00",
                "finished_at": "2026-12-15T10:30:35+08:00",
                "status": "verified",
                "subject": "Sun Life · 市场与策略简报｜测试观点",
                "evidence_url": "https://mika.wang/ops-test/briefs/sunlife-1.html",
                "error": "INTERNAL_TRACE_ONLY_ADMIN",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    issue_dir = pdir / "issues" / "20261215-r13"
    issue_dir.mkdir(parents=True)
    (issue_dir / "run_log.json").write_text(
        json.dumps(
            {
                "generated_at": dt.datetime.now(TZ).isoformat(timespec="seconds"),
                "connector_statuses": [{"connector": "web_search", "est_cost_rmb": 0.025}],
                "llm_meta": {"cost": "¥0.030"},
            }
        ),
        encoding="utf-8",
    )

    # 3. Seed external drop-in task
    ext_dir = tmp_path / "external_tasks"
    ext_dir.mkdir(parents=True)
    (ext_dir / "competitor_watch.json").write_text(
        json.dumps(
            {
                "task_id": "competitor_watch",
                "name": "竞品官网监测",
                "type_label": "网页监测",
                "enabled": True,
                "schedule_text": "每日 09:00",
                "last_status": "verified",
                "last_run_at": "2026-12-15T09:00:05+08:00",
                "latest_headline": "检测到 1 项产品页更新",
                "cost_30d_cny": 0.42,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 4. Seed MCP keys & usage
    mcp_keys = tmp_path / "mcp_keys.json"
    mcp_keys.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "key_id": "sunlife-monthly",
                        "token_sha256": "deadbeef_hash_never_expose",
                        "role": "user",
                        "daily_budget_cny": 3.0,
                        "per_call_max_budget_cny": 2.5,
                        "enabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    mcp_usage = tmp_path / "mcp_usage.jsonl"
    today_s = dt.datetime.now(TZ).date().isoformat()
    mcp_usage.write_text(
        json.dumps({"key_id": "sunlife-monthly", "date": today_s, "actual_cost_cny": 1.35}) + "\n",
        encoding="utf-8",
    )

    # 5. Seed users
    users = UserStore(tmp_path / "users.json")
    users.upsert_user("mika", password="AdminPassword123", role="admin", display_name="Mika")
    users.upsert_user("ops", password="OperPassword123", role="operator", display_name="Ops Lead", allowed_projects=["sunlife"])
    users.upsert_user("annie", password="ViewPassword123", role="viewer", display_name="Annie", allowed_projects=["sunlife"])

    sessions = SessionManager(tmp_path / "secret.key")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    cfg = ControlConfig(
        bot_dir=bot_dir,
        adaptive_projects_root=ab_root,
        external_tasks_dir=ext_dir,
        mcp_keys_file=mcp_keys,
        mcp_usage_file=mcp_usage,
        mcp_healthz_url="http://127.0.0.1:9/healthz",
        base_path="/insightbot",
    )
    return cfg, users, sessions, audit


def test_adaptive_dispatcher_zero_sudo_schedule_and_catchup(tmp_path: Path):
    root = tmp_path / "projects"
    pdir = root / "sunlife"
    ab_models.save_profile(
        pdir,
        {
            "project_id": "sunlife",
            "display_name": "Sun Life",
            "schedule": {
                "enabled": True,
                "hour": 10,
                "minute": 30,
                "days_of_week": [],
                "default_edition": "daily",
                "monthly_first_monday_edition": "monthly_xhs",
            },
            "editions": {
                "daily": {"connectors_only": ["web_search"]},
                "monthly_xhs": {"connectors_only": ["web_search", "justone_xhs"]},
            },
            "delivery": {"recipient": "mika@example.com"},
        },
        snapshot=False,
    )

    # Before window -> skipped
    res_early = ab_runner.dispatch_due_projects(root, now=dt.datetime(2027, 1, 4, 10, 25, tzinfo=TZ))
    assert res_early["ran"] == []
    assert res_early["skipped"][0]["reason"] == "before_window"

    # Inside 20-min catch-up window on 1st Monday -> runs monthly_xhs once
    fake_receipt = {
        "project_id": "sunlife",
        "edition": "monthly_xhs",
        "date": "2027-01-04",
        "status": "verified",
        "issue_id": "20270104-r1",
    }
    with patch.object(ab_runner, "run_scheduled_project", return_value=fake_receipt) as mock_run:
        res_due = ab_runner.dispatch_due_projects(root, now=dt.datetime(2027, 1, 4, 10, 35, tzinfo=TZ))
    assert mock_run.call_count == 1
    assert res_due["ran"][0]["edition"] == "monthly_xhs"

    # Disabled schedule -> skipped even inside time window
    prof = ab_models.load_profile(pdir)
    prof["schedule"]["enabled"] = False
    ab_models.save_profile(pdir, prof, snapshot=False)
    res_paused = ab_runner.dispatch_due_projects(root, now=dt.datetime(2027, 1, 5, 10, 32, tzinfo=TZ))
    assert res_paused["ran"] == []
    assert res_paused["skipped"][0]["reason"] == "disabled"


def test_auth_csrf_rate_limit_and_health_probes(tmp_path: Path):
    cfg, users, sessions, audit = _seed_workspace(tmp_path)
    app = create_app(
        config=cfg,
        user_store=users,
        sessions=sessions,
        audit=audit,
        rate_limiter=LoginRateLimiter(max_failures=3, window_seconds=900),
        base_path="/insightbot",
    )
    client = TestClient(app)

    # CI probe & healthz work without login
    assert client.head("/").status_code == 200
    assert client.get("/insightbot/healthz").json()["status"] == "ok"
    assert client.get("/insightbot/api/overview").status_code == 401

    # Missing CSRF rejected
    assert client.post("/insightbot/api/auth/login", json={"username": "mika", "password": "wrong"}).status_code == 403

    # 3 failed logins trigger 429 rate limit
    for _ in range(3):
        r = client.post("/insightbot/api/auth/login", headers=CSRF, json={"username": "mika", "password": "wrong"})
        assert r.status_code == 401
    r_blk = client.post("/insightbot/api/auth/login", headers=CSRF, json={"username": "mika", "password": "AdminPassword123"})
    assert r_blk.status_code == 429


def test_role_isolation_viewer_operator_admin_and_zero_sudo_mutations(tmp_path: Path):
    cfg, users, sessions, audit = _seed_workspace(tmp_path)
    app = create_app(config=cfg, user_store=users, sessions=sessions, audit=audit, base_path="/insightbot")

    # 1. Viewer: scoped to sunlife, no costs, no errors, no controls, no MCP/audit
    c_view = TestClient(app)
    assert c_view.post("/insightbot/api/auth/login", headers=CSRF, json={"username": "annie", "password": "ViewPassword123"}).status_code == 200
    ov_v = c_view.get("/insightbot/api/overview").json()
    assert [t["uid"] for t in ov_v["tasks"]] == ["adaptive:sunlife"]
    assert ov_v["kpis"]["cost_30d_cny"] is None
    assert ov_v["tasks"][0]["cost_30d_cny"] is None
    assert ov_v["tasks"][0]["last_error"] == ""
    assert ov_v["tasks"][0]["capabilities"] == []
    assert ov_v["tasks"][0]["pending_count"] == 0
    # Masked delivery & no raw colleague feedback in detail
    det_v = c_view.get("/insightbot/api/tasks/adaptive:sunlife").json()
    assert det_v["detail_kind"] == "adaptive_brief"
    assert det_v["pending_feedback"] == []
    assert det_v["structured"]["delivery"]["masked"] is True
    assert det_v["structured"]["feedback_log"] == []
    assert det_v["structured"]["revisions"] == []
    assert det_v["structured"]["profile_rev"] == ""
    assert "mika.wang@yggbi.com" not in json.dumps(det_v, ensure_ascii=False)
    # Unauthorized task & all write/admin routes blocked
    assert c_view.get("/insightbot/api/tasks/rss:Daily_brief").status_code == 404
    assert c_view.post("/insightbot/api/tasks/adaptive:sunlife/toggle", headers=CSRF, json={"enabled": False}).status_code == 403
    assert c_view.patch("/insightbot/api/tasks/adaptive:sunlife/schedule", headers=CSRF, json={"hour": 9, "minute": 0}).status_code == 403
    assert c_view.post("/insightbot/api/tasks/adaptive:sunlife/run-now", headers=CSRF).status_code == 403
    assert c_view.get("/insightbot/api/mcp/summary").status_code == 403
    assert c_view.get("/insightbot/api/audit").status_code == 403

    # 2. Operator: controls sunlife only, still blocked from run-now / MCP / audit / other projects
    c_op = TestClient(app)
    assert c_op.post("/insightbot/api/auth/login", headers=CSRF, json={"username": "ops", "password": "OperPassword123"}).status_code == 200
    assert c_op.post("/insightbot/api/tasks/adaptive:sunlife/toggle", headers=CSRF, json={"enabled": False}).status_code == 200
    assert c_op.patch("/insightbot/api/tasks/adaptive:sunlife/schedule", headers=CSRF, json={"hour": 9, "minute": 15, "days_of_week": [0, 1, 2, 3, 4]}).status_code == 200
    assert c_op.post("/insightbot/api/tasks/adaptive:sunlife/feedback", headers=CSRF, json={"queue": "team_suggestions", "index": 0, "decision": "reviewed"}).status_code == 200
    assert c_op.post("/insightbot/api/tasks/adaptive:sunlife/run-now", headers=CSRF).status_code == 403
    assert c_op.post("/insightbot/api/tasks/rss:Daily_brief/toggle", headers=CSRF, json={"enabled": False}).status_code == 404
    assert c_op.get("/insightbot/api/mcp/summary").status_code == 403

    # Verify profile.yaml persisted cleanly with revision snapshot
    prof_after = ab_models.load_profile(cfg.adaptive_projects_root / "sunlife")
    assert prof_after["schedule"]["enabled"] is False
    assert prof_after["schedule"]["hour"] == 9 and prof_after["schedule"]["minute"] == 15
    assert prof_after["schedule"]["days_of_week"] == [0, 1, 2, 3, 4]
    assert list((cfg.adaptive_projects_root / "sunlife" / "revisions").glob("*.yaml"))

    # 3. Admin: sees all 3 tasks (adaptive + rss + external), costs, MCP keys (no hashes), audit log, and controls RSS + run-now
    c_adm = TestClient(app)
    assert c_adm.post("/insightbot/api/auth/login", headers=CSRF, json={"username": "mika", "password": "AdminPassword123"}).status_code == 200
    ov_a = c_adm.get("/insightbot/api/overview").json()
    uids = {t["uid"] for t in ov_a["tasks"]}
    assert uids == {"adaptive:sunlife", "rss:Daily_brief", "external:competitor_watch"}
    assert ov_a["kpis"]["cost_30d_cny"] == 0.475

    # RSS channel secrets must NEVER leak, while full sections & rss_sources are structured
    rss_det = c_adm.get("/insightbot/api/tasks/rss:Daily_brief").json()
    assert rss_det["detail_kind"] == "editorial_rss"
    assert rss_det["structured"]["rss_stats"]["total"] == 1
    assert rss_det["structured"]["sections"][0]["name"] == "💡 营销行业"
    assert "SUPER_SECRET_NEVER_EXPOSE" not in json.dumps(rss_det, ensure_ascii=False)

    # Admin adaptive detail includes full delivery, semantic, guidelines, and run cost
    ab_det = c_adm.get("/insightbot/api/tasks/adaptive:sunlife").json()
    assert ab_det["structured"]["delivery"]["masked"] is False
    assert ab_det["structured"]["delivery"]["recipient"] == "mika.wang@yggbi.com"
    assert ab_det["recent_runs"][0]["cost_cny"] == 0.055

    # Admin toggles & reschedules Daily_brief atomically
    assert c_adm.post("/insightbot/api/tasks/rss:Daily_brief/toggle", headers=CSRF, json={"enabled": False}).status_code == 200
    assert c_adm.patch("/insightbot/api/tasks/rss:Daily_brief/schedule", headers=CSRF, json={"hour": 8, "minute": 45, "days_of_week": []}).status_code == 200
    tasks_after = json.loads((cfg.bot_dir / "tasks.json").read_text(encoding="utf-8"))
    assert tasks_after["tasks"]["Daily_brief"]["enabled"] is False
    assert tasks_after["tasks"]["Daily_brief"]["schedule"] == {"hour": 8, "minute": 45}

    # Admin views & toggles MCP key (no token hash leaked)
    mcp_res = c_adm.get("/insightbot/api/mcp/summary").json()
    assert "deadbeef_hash_never_expose" not in json.dumps(mcp_res)
    assert mcp_res["keys"][0]["spend_today_cny"] == 1.35
    assert c_adm.post("/insightbot/api/mcp/keys/sunlife-monthly/toggle", headers=CSRF, json={"enabled": False}).status_code == 200

    # Admin emergency run-now (mocked Popen)
    with patch("insightbot.control_tower.adapters.subprocess.Popen") as mock_popen:
        mock_popen.return_value.pid = 42424
        rn = c_adm.post("/insightbot/api/tasks/adaptive:sunlife/run-now", headers=CSRF)
    assert rn.status_code == 200 and rn.json()["pid"] == 42424

    # Audit log recorded every mutation
    aud_entries = c_adm.get("/insightbot/api/audit").json()["entries"]
    actions = {e["action"] for e in aud_entries}
    assert {"login", "task_toggle", "task_schedule_update", "feedback_triage", "mcp_key_toggle", "task_run_now"} <= actions

    # Disabling viewer immediately invalidates their active session cookie
    assert users.set_enabled("annie", False) is True
    assert c_view.get("/insightbot/api/overview").status_code == 401


def test_public_summary_traffic_lights_audience_and_zero_leakage(tmp_path: Path):
    cfg, users, sessions, audit = _seed_workspace(tmp_path)
    # Add an explicit external task (red) and a hidden secret task (public_visible=False)
    (cfg.external_tasks_dir / "client_feed.json").write_text(
        json.dumps(
            {
                "task_id": "client_feed",
                "name": "客户公开舆情监测",
                "type_label": "舆情监测",
                "enabled": True,
                "last_status": "failed",
                "audience": "both",
                "public_summary": "同步监测公开社媒与媒体声量变化。",
                "last_error": "SECRET_STACKTRACE_DO_NOT_LEAK",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (cfg.external_tasks_dir / "secret_pitch.json").write_text(
        json.dumps(
            {
                "task_id": "secret_pitch",
                "name": "未公开比稿项目",
                "public_visible": False,
                "enabled": True,
                "last_status": "verified",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app = create_app(config=cfg, user_store=users, sessions=sessions, audit=audit, base_path="/insightbot")
    client = TestClient(app)

    r = client.get("/insightbot/api/public/summary")
    assert r.status_code == 200
    data = r.json()
    assert data["overall_light"] == "red"
    names = [t["name"] for t in data["tasks"]]
    assert "未公开比稿项目" not in names
    assert "Sun Life 香港永明金融" in names
    assert "每日营销简报" in names
    assert "客户公开舆情监测" in names

    by_name = {t["name"]: t for t in data["tasks"]}
    # Daily_brief: verified + enabled + 0 pending -> green
    assert by_name["每日营销简报"]["traffic_light"] == "green"
    assert by_name["每日营销简报"]["audience"] == "internal"
    # Sun Life: has 1 pending team suggestion in seed -> yellow
    assert by_name["Sun Life 香港永明金融"]["traffic_light"] == "yellow"
    # Client feed: failed -> red, audience=both
    assert by_name["客户公开舆情监测"]["traffic_light"] == "red"
    assert by_name["客户公开舆情监测"]["audience"] == "both"
    assert by_name["客户公开舆情监测"]["audience_label"] == "内外部"

    # Strict zero-leakage check on public payload
    dumped = json.dumps(data, ensure_ascii=False)
    for forbidden in (
        "mika.wang@yggbi.com",
        "annie@yggbi.com",
        "ops-test/briefs",
        "SUPER_SECRET_NEVER_EXPOSE",
        "INTERNAL_TRACE_ONLY_ADMIN",
        "SECRET_STACKTRACE_DO_NOT_LEAK",
        "deadbeef_hash_never_expose",
        "cost_30d_cny",
        "artifact_url",
    ):
        assert forbidden not in dumped, f"Public summary leaked {forbidden!r}"
