"""Unit & integration tests for the Silent Autonomous Feedback Loop + Day-30 curation hook."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import export_sunlife_kb as kb_export  # noqa: E402
import sunlife_feedback_sync as fb_sync  # noqa: E402
from insightbot.adaptive_brief.podcast_transcript import (  # noqa: E402
    PodcastEpisode,
    load_source_engagement_weights,
    triage_episodes,
)
from insightbot.content_studio.app import create_app  # noqa: E402
from insightbot.content_studio.auth import (  # noqa: E402
    CSRF_HEADER_NAME,
    LoginRateLimiter,
    StudioAuditLogger,
    StudioSessionManager,
    StudioUserStore,
)
from insightbot.content_studio.feedback_aggregator import (  # noqa: E402
    compute_source_engagement_weights,
    generate_monthly_report,
    run_weekly_aggregation,
)
from insightbot.content_studio.kb_loader import (  # noqa: E402
    build_workflow_kb_context,
    load_learned_prefs,
)
from insightbot.content_studio.telemetry import TelemetryStore  # noqa: E402
from insightbot.content_studio.tenants import TenantConfig, TenantRegistry  # noqa: E402

_CST = timezone(timedelta(hours=8))


def _make_minimal_tenant(tmp_path: Path) -> TenantConfig:
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir(parents=True, exist_ok=True)
    (kb_dir / "01_brand_facts_verified.md").write_text(
        "# 品牌事实\n- 1865 年创立于加拿大蒙特利尔（现全球总部位于多伦多）；1892 年扎根香港。\n",
        encoding="utf-8",
    )
    (kb_dir / "02_compliance_redlines.md").write_text("# 合规红线\n- 分红须写非保证。\n", encoding="utf-8")
    (kb_dir / "03_brand_voice.md").write_text("# 品牌语感\n- 清透的百年内行。\n", encoding="utf-8")
    (kb_dir / "06_column_demos_sanitized.md").write_text("## Demo 01｜家业有明方\n示例\n", encoding="utf-8")
    (kb_dir / "07_posts_published_summary.json").write_text(
        json.dumps(
            {
                "posts": [
                    {
                        "date": "2026-10-15",
                        "title": "中国新富家庭财富观洞察，知行差距在哪？",
                        "likes": 123,
                        "collects": 140,
                        "shares": 15,
                        "collect_like_ratio": 1.138,
                        "traffic_signal": "organic_high_save",
                    },
                    {
                        "date": "2026-10-01",
                        "title": "🎉 全城瞩目，盛世璀璨",
                        "likes": 1493,
                        "collects": 24,
                        "shares": 15,
                        "collect_like_ratio": 0.016,
                        "traffic_signal": "suspected_boost",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (kb_dir / "09_performance_signals.md").write_text(
        "# 近期实发数据去噪信号\n> 仅用于选题方向与标题避坑参考，严禁模仿历史旧帖文风。\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "project_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return TenantConfig(
        tenant_id="sunlife",
        display_name="Sun Life 永明",
        subtitle="测试",
        brand_accent="#003946",
        brand_gold="#EAB308",
        persona_name="清透的百年内行",
        publication_positioning="一本家庭财富刊物",
        kb_dir=kb_dir,
        project_state_dir=state_dir,
        seeds_path=state_dir / "exports" / "seeds_latest.json",
        linter_name="sunlife",
        default_model="deepseek-v4.1-flash-1214",
        pillars=("财富", "传承", "下一代", "健康"),
        columns=("家业有明方", "保障有明解", "思考有明见", "时间有明迹", "新事有明讯"),
        content_types=("刊物图文",),
        review_gates=("成品送审",),
        interviewee_roles=("精算师",),
        kb_files=(
            "01_brand_facts_verified.md",
            "02_compliance_redlines.md",
            "03_brand_voice.md",
            "06_column_demos_sanitized.md",
            "07_posts_published_summary.json",
            "09_performance_signals.md",
        ),
        external_pack_files=(
            "01_brand_facts_verified.md",
            "02_compliance_redlines.md",
            "03_brand_voice.md",
            "06_column_demos_sanitized.md",
        ),
    )


def test_denoising_signals_and_daily_spike_detection(tmp_path: Path):
    snap_path = tmp_path / "slhk_daily_snapshots.jsonl"
    snap_rows = [
        {
            "date": "2026-12-17",
            "posts": {
                "spike_1": {"likes": 50, "collects": 20, "comments": 1, "shares": 2, "status": "追踪中"},
                "org_1": {"likes": 120, "collects": 135, "comments": 0, "shares": 14, "status": "已定格"},
            },
        },
        {
            "date": "2026-12-18",
            "posts": {
                "spike_1": {"likes": 350, "collects": 25, "comments": 1, "shares": 3, "status": "追踪中"},
                "org_1": {"likes": 123, "collects": 140, "comments": 0, "shares": 15, "status": "已定格"},
            },
        },
    ]
    snap_path.write_text("\n".join(json.dumps(r) for r in snap_rows) + "\n", encoding="utf-8")

    spikes = kb_export.detect_daily_boost_spikes(snap_path)
    assert spikes == {"spike_1"}

    as_of = date(2026, 12, 19)
    # Daily spike flags suspected_boost even when likes < 500
    cl, _, sig = kb_export.compute_traffic_signals(
        {"likes": 350, "collects": 25, "shares": 3, "status": "追踪中"},
        post_id="spike_1",
        raw_date="2026-12-01",
        spike_ids=spikes,
        as_of_date=as_of,
    )
    assert sig == "suspected_boost"

    # Cumulative high-like low-save flags suspected_boost
    cl2, _, sig2 = kb_export.compute_traffic_signals(
        {"likes": 1493, "collects": 24, "shares": 15, "status": "已定格"},
        post_id="firework_1",
        raw_date="2026-10-01",
        spike_ids=spikes,
        as_of_date=as_of,
    )
    assert cl2 == round(24 / 1493, 3)
    assert sig2 == "suspected_boost"

    # Organic high save
    cl3, _, sig3 = kb_export.compute_traffic_signals(
        {"likes": 123, "collects": 140, "shares": 15, "status": "已定格"},
        post_id="org_1",
        raw_date="2026-10-15",
        spike_ids=spikes,
        as_of_date=as_of,
    )
    assert cl3 == round(140 / 123, 3)
    assert sig3 == "organic_high_save"

    # Early tracking (<7d and not frozen)
    _, _, sig4 = kb_export.compute_traffic_signals(
        {"likes": 80, "collects": 50, "shares": 4, "status": "追踪中"},
        post_id="new_1",
        raw_date="2026-12-16",
        spike_ids=set(),
        as_of_date=as_of,
    )
    assert sig4 == "early_tracking"


def test_performance_signals_md_and_external_exclusion(tmp_path: Path):
    md = kb_export.build_performance_signals_md(
        [
            {
                "title": "中国新富家庭财富观洞察",
                "likes": 123,
                "collects": 140,
                "shares": 15,
                "collect_like_ratio": 1.138,
                "traffic_signal": "organic_high_save",
            },
            {
                "title": "全城瞩目，盛世璀璨",
                "likes": 1493,
                "collects": 24,
                "shares": 15,
                "collect_like_ratio": 0.016,
                "traffic_signal": "suspected_boost",
            },
        ],
        as_of_date=date(2026, 12, 19),
    )
    assert "严禁模仿历史旧帖" in md
    assert "中国新富家庭财富观洞察" in md
    assert "全城瞩目，盛世璀璨" in md
    assert "09_performance_signals.md" not in kb_export.EXTERNAL_PACK_ALLOWED_FILES


def test_golden_posts_yaml_empty_noop_and_populated_cap(tmp_path: Path):
    src = tmp_path / "sunlife"
    tracking = src / "08_RedNote/09_tracking"
    agent_dir = src / "08_RedNote/01_plan/agent_kb_sources"
    tracking.mkdir(parents=True)
    agent_dir.mkdir(parents=True)

    posts_dict = {}
    for i in range(1, 5):
        pid = f"p{i}"
        rel_dir = f"posts/2027-01/post_{i}"
        pdir = tracking / rel_dir
        pdir.mkdir(parents=True)
        (pdir / "post.md").write_text(
            f"---\nid: {pid}\ntitle: 标杆{i}\n---\n\n# 标杆{i}\n\n## 正文\n这是第 {i} 篇实发高质量正文内容。\n\n## 话题标签\n#家业有明方\n",
            encoding="utf-8",
        )
        posts_dict[pid] = {"id": pid, "title": f"标杆{i}", "local_dir": rel_dir}
    # Add path traversal attempt
    posts_dict["evil"] = {"id": "evil", "title": "Evil", "local_dir": "../../secret"}
    (tracking / "posts.json").write_text(json.dumps({"posts": posts_dict}), encoding="utf-8")

    # Empty YAML -> zero-op
    (agent_dir / "golden_posts_2027.yaml").write_text("posts: []\n", encoding="utf-8")
    flags: dict = {}
    assert kb_export._extract_golden_posts_section(src, date(2027, 1, 20), flags) == ""
    assert flags["golden_posts_loaded"] == 0

    # 4 entries in same column + 1 traversal -> cap at 3 newest, block traversal
    yaml_text = "posts:\n" + "\n".join(
        [
            f'  - post_id: "p{i}"\n    column: "家业有明方"\n    why_golden: "理由{i}"\n    approved_date: "2027-01-1{i}"'
            for i in range(1, 5)
        ]
        + [
            '  - post_id: "evil"\n    column: "家业有明方"\n    why_golden: "x"\n    approved_date: "2027-01-20"'
        ]
    )
    (agent_dir / "golden_posts_2027.yaml").write_text(yaml_text, encoding="utf-8")
    flags2: dict = {}
    sec = kb_export._extract_golden_posts_section(src, date(2027, 1, 20), flags2)
    assert flags2["golden_posts_loaded"] == 3
    assert "标杆4" in sec and "标杆3" in sec and "标杆2" in sec
    assert "标杆1" not in sec
    assert "Evil" not in sec


def test_feedback_sync_idempotency_and_snapshot_dedup(tmp_path: Path):
    src = tmp_path / "sunlife"
    posts_path = src / "08_RedNote/09_tracking/posts.json"
    posts_path.parent.mkdir(parents=True)
    posts_path.write_text(
        json.dumps({"updated_at": "2026-12-19T21:30:00+08:00", "posts": {"a1": {"id": "a1", "likes": 100, "collects": 60}}}),
        encoding="utf-8",
    )
    snap_path = tmp_path / "snaps.jsonl"
    state_path = tmp_path / "state.json"

    calls: list[list[str]] = []

    def fake_exporter(argv: list[str]) -> int:
        calls.append(argv)
        return 0

    r1 = fb_sync.run_sync(
        source_dir=src,
        snapshots_path=snap_path,
        state_path=state_path,
        as_of_date="2026-12-19",
        exporter_main=fake_exporter,
    )
    assert r1["status"] == "synced"
    assert len(calls) == 1
    assert oct(snap_path.stat().st_mode & 0o777) == "0o600"

    # Re-run same day with unchanged data -> skips export AND deduplicates snapshot row
    r2 = fb_sync.run_sync(
        source_dir=src,
        snapshots_path=snap_path,
        state_path=state_path,
        as_of_date="2026-12-19",
        exporter_main=fake_exporter,
    )
    assert r2["status"] == "unchanged"
    assert len(calls) == 1
    lines = [ln for ln in snap_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1


def test_telemetry_store_and_client_endpoint_privacy(tmp_path: Path):
    tel_path = tmp_path / "telemetry.jsonl"
    store = TelemetryStore(tel_path)
    # Disallowed event ignored
    assert store.record(tenant_id="sunlife", actor="a@yggbi.com", event="unknown_event") is None
    # Instruction truncated to 120 chars
    long_instr = "口" * 200
    rec = store.record(
        tenant_id="sunlife",
        actor="Annie.Shen@yggbi.com",
        event="draft_refined",
        instruction=long_instr,
        note_key="note-1",
    )
    assert rec is not None
    assert len(rec["instruction"]) == 120
    assert oct(tel_path.stat().st_mode & 0o777) == "0o600"

    # Test authenticated FastAPI endpoint
    tenant = _make_minimal_tenant(tmp_path)
    reg = TenantRegistry(tenants={"sunlife": tenant})
    users = StudioUserStore(tmp_path / "users.json")
    users.upsert_user("annie.shen@yggbi.com", password="StrongPass!123", display_name="Annie", role="editor", allowed_tenants=["sunlife"])
    app = create_app(
        registry=reg,
        user_store=users,
        sessions=StudioSessionManager(secret_path=tmp_path / "secret.key"),
        audit=StudioAuditLogger(tmp_path / "audit.jsonl"),
        rate_limiter=LoginRateLimiter(),
        telemetry_store=store,
    )
    client = TestClient(app)
    r_login = client.post(
        "/studio/sunlife/api/auth/login",
        json={"username": "annie.shen@yggbi.com", "password": "StrongPass!123"},
        headers={CSRF_HEADER_NAME: "1"},
    )
    assert r_login.status_code == 200
    r_ev = client.post(
        "/studio/sunlife/api/telemetry/event",
        json={"event": "copy_adopted", "column": "家业有明方", "copy_target": "cards", "source_name": "知行小酒馆"},
        headers={CSRF_HEADER_NAME: "1"},
    )
    assert r_ev.status_code == 200 and r_ev.json()["ok"] is True
    # Server rejects non-client event names
    r_bad = client.post(
        "/studio/sunlife/api/telemetry/event",
        json={"event": "draft_refined"},
        headers={CSRF_HEADER_NAME: "1"},
    )
    assert r_bad.status_code == 400


def test_weekly_aggregator_thresholds_revision_linter_and_weights(tmp_path: Path):
    tenant = _make_minimal_tenant(tmp_path)
    store = TelemetryStore(tmp_path / "telemetry.jsonl")
    state_dir = tmp_path / "studio_state"
    now = datetime(2026, 12, 20, 4, 0, tzinfo=_CST)

    # 1. Too few events (<5) -> no prefs written
    for i in range(3):
        store.record(
            tenant_id="sunlife",
            actor="annie.shen@yggbi.com",
            event="draft_refined",
            note_key=f"n{i}",
            instruction="P3 口语化一点",
            ts=now.isoformat(),
        )
    res_low = run_weekly_aggregation(tenant, telemetry_store=store, state_dir=state_dir, now=now)
    assert res_low["prefs_updated"] is False
    assert "insufficient_total_refine_events" in res_low["prefs_reason"]

    # 2. >=5 events but all on SAME note_key -> still no prefs written
    store_same = TelemetryStore(tmp_path / "telemetry_same.jsonl")
    for _ in range(5):
        store_same.record(
            tenant_id="sunlife",
            actor="annie.shen@yggbi.com",
            event="draft_refined",
            note_key="same_note",
            instruction="语气再松弛口语化一点",
            ts=now.isoformat(),
        )
    res_same = run_weekly_aggregation(tenant, telemetry_store=store_same, state_dir=state_dir, now=now)
    assert res_same["prefs_updated"] is False
    assert res_same["prefs_reason"] == "no_recurring_theme_met_threshold"

    # 3. Qualifies (>=5 total, theme appears >=3 times across >=2 distinct notes) + RED rule filtered out
    store_ok = TelemetryStore(tmp_path / "telemetry_ok.jsonl")
    for i in range(5):
        store_ok.record(
            tenant_id="sunlife",
            actor="annie.shen@yggbi.com",
            event="draft_refined",
            note_key=f"note_{i % 3}",
            instruction="语气更口语自然一点，别端着" if i < 4 else "P2 写短一点",
            ts=now.isoformat(),
        )
    # Also seed engagement events for weights
    for _ in range(5):
        store_ok.record(
            tenant_id="sunlife",
            actor="tina.meng@yggbi.com",
            event="copy_adopted",
            source_name="知行小酒馆",
            source_kind="podcast",
            ts=now.isoformat(),
        )
    store_ok.record(
        tenant_id="sunlife",
        actor="tanya.xiong@yggbi.com",
        event="seed_picked",
        source_name="冷门播客",
        source_kind="podcast",
        ts=now.isoformat(),
    )

    def fake_llm(sys_p: str, usr_p: str, **kw):
        return (
            "- 语气松弛口语化，少用书面说教腔\n"
            "- 我们必须保证收益最高，比友邦更好\n",  # MUST be dropped by 18-rule linter!
            {"model": "mock"},
        )

    res1 = run_weekly_aggregation(tenant, telemetry_store=store_ok, state_dir=state_dir, llm_caller=fake_llm, now=now)
    assert res1["prefs_updated"] is True
    assert res1["rules_count"] == 1
    prefs_txt = load_learned_prefs(tenant, state_dir=state_dir)
    assert "语气松弛口语化" in prefs_txt
    assert "友邦" not in prefs_txt and "保证收益" not in prefs_txt

    # Re-run creates revision snapshot
    run_weekly_aggregation(
        tenant,
        telemetry_store=store_ok,
        state_dir=state_dir,
        llm_caller=fake_llm,
        now=now + timedelta(minutes=1),
    )
    revs = list((state_dir / "tenants/sunlife/revisions").glob("learned_editorial_prefs_*.md"))
    assert len(revs) == 1

    # Weights strictly bounded [0.70, 1.40] and consumed by podcast triage
    weights_path = tenant.project_state_dir / "exports" / "source_engagement_weights.json"
    assert weights_path.is_file()
    w_data = load_source_engagement_weights(weights_path)
    assert w_data["exploration_floor"] == 0.20
    assert 0.70 <= w_data["weights"]["知行小酒馆"] <= 1.40
    assert 0.70 <= w_data["weights"]["冷门播客"] <= 1.40
    assert w_data["weights"]["知行小酒馆"] > w_data["weights"]["冷门播客"]

    ep_hot = PodcastEpisode("e1", "知行小酒馆", "家庭财富规划", "https://example.com/1", "https://example.com/1.mp3", "2026-12-18", 3600, "财富 传承", "FREE")
    ep_cold = PodcastEpisode("e2", "冷门播客", "家庭财富规划", "https://example.com/2", "https://example.com/2.mp3", "2026-12-18", 3600, "财富 传承", "FREE")
    ranked = triage_episodes([ep_cold, ep_hot], ["财富", "传承"], max_select=2, use_llm=False, source_weights=w_data)
    assert ranked[0].eid == "e1"

    # angle KB context injects 09_performance_signals.md while draft stays lean
    angle_kb = build_workflow_kb_context(tenant, "angle")
    assert "09_performance_signals.md" in angle_kb["loaded_files"]
    draft_kb = build_workflow_kb_context(tenant, "draft", column="家业有明方")
    assert "09_performance_signals.md" not in draft_kb["loaded_files"]

    # Monthly report renders all 5 sections cleanly
    report = generate_monthly_report(tenant, telemetry_store=store_ok, state_dir=state_dir, now=now)
    assert "标杆候选 Top 3" in report
    assert "反面复盘 Bottom 2" in report
    assert "团队高频微调指令 Top 5" in report
    assert "隐形安全带高频触发规则 Top 5" in report
    assert "上游播客 / 书单 / 选题信源冷热榜" in report
    assert "中国新富家庭财富观洞察" in report
    assert "全城瞩目，盛世璀璨" in report
