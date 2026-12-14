"""Unit & integration tests for social-fetch MCP server and frozen Qiangua guardrail."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from insightbot.adaptive_brief import cli, connectors, mcp_auth, mcp_client, mcp_server, models


class QianguaFrozenGuardrailTests(unittest.TestCase):
    def test_qiangua_connector_is_frozen_and_never_calls_network(self) -> None:
        facts, metrics, st = connectors.QianguaConnector().collect(
            {"enabled": True, "keywords": ["咖啡"]},
            start_fact_idx=1,
        )
        self.assertEqual(facts, [])
        self.assertEqual(metrics, [])
        self.assertEqual(st.status, "skipped")
        self.assertEqual(st.api_calls, 0)
        self.assertIn("已冻结", st.note)


class SocialFetchMcpAuthAndServerTests(unittest.TestCase):
    def test_keygen_verify_scope_and_budget_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            keys_file = Path(tmp) / "keys.json"
            usage_file = Path(tmp) / "usage.jsonl"

            admin_info = mcp_auth.generate_api_key("mika-admin", role="admin", daily_budget_cny=10.0, per_call_max_budget_cny=3.0, keys_path=keys_file)
            user_info = mcp_auth.generate_api_key("guest-user", role="user", daily_budget_cny=1.0, per_call_max_budget_cny=0.5, keys_path=keys_file)

            admin = mcp_auth.verify_bearer_token(f"Bearer {admin_info['token']}", keys_path=keys_file)
            user = mcp_auth.verify_bearer_token(f"Bearer {user_info['token']}", keys_path=keys_file)
            self.assertEqual(admin.role, "admin")
            self.assertEqual(user.role, "user")

            mcp_auth.check_tool_scope(admin, "social_fetch_raw")
            with self.assertRaises(mcp_auth.McpScopeError):
                mcp_auth.check_tool_scope(user, "social_fetch_raw")

            with self.assertRaises(mcp_auth.McpBudgetError):
                mcp_auth.check_budget_for_call(user, 0.8, usage_path=usage_file)
            mcp_auth.record_key_spend(user.key_id, tool="social_fetch_search", est_cost_cny=0.9, usage_path=usage_file)
            with self.assertRaises(mcp_auth.McpBudgetError):
                mcp_auth.check_budget_for_call(user, 0.2, usage_path=usage_file)

    def test_streamable_http_server_auth_health_and_jsonrpc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            keys_file = Path(tmp) / "keys.json"
            usage_file = Path(tmp) / "usage.jsonl"
            user_info = mcp_auth.generate_api_key("mika-user", role="user", keys_path=keys_file)

            httpd = mcp_server.build_http_server(
                host="127.0.0.1",
                port=0,
                base_path="/social-fetch-mcp",
                keys_path=keys_file,
                usage_path=usage_file,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}/social-fetch-mcp"
                with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode())["status"], "ok")

                req_no_auth = urllib.request.Request(
                    f"{base}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_auth, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                req_list = urllib.request.Request(
                    f"{base}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {user_info['token']}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_list, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode())
                    names = {t["name"] for t in body["result"]["tools"]}
                    self.assertIn("social_fetch_status", names)
                    self.assertIn("social_fetch_search", names)
                    self.assertNotIn("social_fetch_raw", names)

                req_raw = urllib.request.Request(
                    f"{base}/mcp",
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "social_fetch_raw", "arguments": {"vendor": "justone", "endpoint": "/api/weibo/hot-search/v1", "dry_run": True}},
                    }).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {user_info['token']}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_raw, timeout=5) as resp:
                    body = json.loads(resp.read().decode())
                    self.assertEqual(body["error"]["code"], -32003)

                req_cat = urllib.request.Request(
                    f"{base}/mcp",
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "social_fetch_catalog", "arguments": {"platform": "xhs"}},
                    }).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {user_info['token']}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_cat, timeout=5) as resp:
                    body = json.loads(resp.read().decode())
                    self.assertFalse(body["result"]["isError"])
                    self.assertGreaterEqual(body["result"]["structuredContent"]["count"], 5)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_collect_via_mcp_end_to_end_with_exclude_urls_and_actual_spend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            keys_file = Path(tmp) / "keys.json"
            usage_file = Path(tmp) / "usage.jsonl"
            proj_key = mcp_auth.generate_api_key(
                "proj-sunlife",
                role="user",
                daily_budget_cny=5.0,
                per_call_max_budget_cny=3.0,
                keys_path=keys_file,
            )

            httpd = mcp_server.build_http_server(
                host="127.0.0.1",
                port=0,
                base_path="/social-fetch-mcp",
                keys_path=keys_file,
                usage_path=usage_file,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()

            seen_calls: list[tuple[str, set[str]]] = []

            class _FakeWeb:
                def collect(self, cfg, start_fact_idx, exclude_urls=None):
                    seen_calls.append(("web_search", set(exclude_urls or set())))
                    return (
                        [
                            models.TextFact(
                                fact_id="F001",
                                connector="web_search",
                                source_name="News",
                                title="Web article",
                                content="Web body",
                                content_level="web_article",
                                url="https://example.com/web1",
                                published_at="2026-12-08",
                            )
                        ],
                        [],
                        models.ConnectorStatus("web_search", "ok", facts_count=1, api_calls=1, est_cost_rmb=0.005),
                    )

            class _FakeXhs:
                def collect(self, cfg, start_fact_idx, exclude_urls=None):
                    ex = set(exclude_urls or set())
                    seen_calls.append(("justone_xhs", ex))
                    candidates = [
                        ("old1", "https://www.xiaohongshu.com/explore/old1"),
                        ("new1", "https://www.xiaohongshu.com/explore/new1"),
                    ]
                    facts = [
                        models.TextFact(
                            fact_id=f"F{idx:03d}",
                            connector="justone_xhs",
                            source_name="小红书",
                            title=f"Note {nid}",
                            content="Note body",
                            content_level="full_body",
                            url=url,
                            published_at="2026-12-08",
                        )
                        for idx, (nid, url) in enumerate(candidates, 1)
                        if url not in ex
                    ]
                    metrics = [
                        models.MetricFact(
                            metric_id="M001",
                            connector="justone_xhs",
                            title="XHS stats",
                            window="30d",
                            methodology="median",
                            columns=["关键词"],
                            rows=[{"关键词": "港险"}],
                        )
                    ]
                    return facts, metrics, models.ConnectorStatus("justone_xhs", "ok", len(facts), 1, api_calls=2, est_cost_rmb=0.30)

            class _FakeDouyin:
                def collect(self, cfg, start_fact_idx, exclude_urls=None):
                    seen_calls.append(("justone_douyin", set(exclude_urls or set())))
                    return (
                        [
                            models.TextFact(
                                fact_id="F001",
                                connector="justone_douyin",
                                source_name="抖音",
                                title="Douyin video",
                                content="Video desc",
                                content_level="search_snippet",
                                url="https://www.douyin.com/video/123",
                                published_at="2026-12-08",
                            )
                        ],
                        [],
                        models.ConnectorStatus("justone_douyin", "ok", facts_count=1, api_calls=1, est_cost_rmb=0.10),
                    )

            profile = {
                "project_id": "sunlife",
                "display_name": "Sun Life",
                "semantic": {"brand": "Sun Life"},
                "collection": {
                    "mode": "mcp",
                    "mcp": {
                        "url": f"http://127.0.0.1:{port}/social-fetch-mcp/mcp",
                        "token_env": "SUNLIFE_MCP_TOKEN",
                    },
                },
                "connectors": {
                    "web_search": {"enabled": True, "queries": ["Sun Life 2026"]},
                    "justone_xhs": {
                        "enabled": True,
                        "keywords": ["港险"],
                        "max_search_calls": 1,
                        "max_detail_calls": 1,
                        "max_comment_calls": 0,
                        "time_filter": "ONE_MONTH",
                    },
                    "justone_douyin": {
                        "enabled": True,
                        "keywords": ["香港保险"],
                        "max_search_calls": 1,
                        "max_comment_calls": 0,
                    },
                    "qiangua": {"enabled": True},
                },
            }

            try:
                fake_registry = {
                    **connectors.CONNECTOR_REGISTRY,
                    "web_search": _FakeWeb(),
                    "justone_xhs": _FakeXhs(),
                    "justone_douyin": _FakeDouyin(),
                }
                with (
                    patch.dict(connectors.CONNECTOR_REGISTRY, fake_registry, clear=True),
                    patch.object(mcp_client, "resolve_mcp_token", return_value=proj_key["token"]),
                ):
                    facts, metrics, statuses = mcp_client.collect_via_mcp(
                        profile,
                        exclude_urls={"https://www.xiaohongshu.com/explore/old1"},
                    )
                self.assertEqual([f.fact_id for f in facts], ["F001", "F002", "F003"])
                self.assertEqual([f.url for f in facts], [
                    "https://example.com/web1",
                    "https://www.xiaohongshu.com/explore/new1",
                    "https://www.douyin.com/video/123",
                ])
                self.assertEqual([m.metric_id for m in metrics], ["M001"])
                xhs_st = next(s for s in statuses if s.connector == "justone_xhs")
                self.assertIn("[via social-fetch-mcp]", xhs_st.note)
                # Verify actual spend (0.30 + 0.10 = 0.40) recorded on project MCP key
                spent = mcp_auth.get_key_daily_spend("proj-sunlife", usage_path=usage_file)
                self.assertAlmostEqual(spent, 0.40, places=4)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_collect_via_mcp_enforces_budget_without_silent_local_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            keys_file = Path(tmp) / "keys.json"
            usage_file = Path(tmp) / "usage.jsonl"
            tight_key = mcp_auth.generate_api_key(
                "tight-proj",
                role="user",
                daily_budget_cny=0.10,
                per_call_max_budget_cny=0.10,
                keys_path=keys_file,
            )
            httpd = mcp_server.build_http_server(
                host="127.0.0.1",
                port=0,
                base_path="/social-fetch-mcp",
                keys_path=keys_file,
                usage_path=usage_file,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            profile = {
                "project_id": "tight",
                "display_name": "Tight",
                "collection": {
                    "mode": "mcp",
                    "mcp": {"url": f"http://127.0.0.1:{port}/social-fetch-mcp/mcp"},
                },
                "connectors": {
                    "justone_xhs": {"enabled": True, "keywords": ["港险", "保诚"], "max_search_calls": 2},
                },
            }
            try:
                with (
                    patch.object(mcp_client, "resolve_mcp_token", return_value=tight_key["token"]),
                    patch.object(mcp_client, "collect_all") as local_collect_mock,
                ):
                    facts, metrics, statuses = mcp_client.collect_via_mcp(profile)
                self.assertEqual(facts, [])
                self.assertEqual(metrics, [])
                self.assertEqual(statuses[0].status, "failed")
                self.assertIn("-32004", statuses[0].note)
                local_collect_mock.assert_not_called()
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_cli_run_issue_dispatches_to_mcp_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            pdir = models.project_dir("demo", root=state_root)
            models.save_profile(
                pdir,
                {
                    "project_id": "demo",
                    "display_name": "Demo Brand",
                    "semantic": {"brand": "Demo Brand"},
                    "procedural": {"max_findings": 1, "guidelines": []},
                    "collection": {"mode": "mcp"},
                    "connectors": {"justone_xhs": {"enabled": True, "keywords": ["Demo"]}},
                    "delivery": {"recipient": "owner@example.com", "publish_readonly_web": False},
                },
            )
            sample_fact = models.TextFact(
                fact_id="F001",
                connector="justone_xhs",
                source_name="小红书",
                title="Grounded note",
                content="Body",
                content_level="full_body",
                url="https://www.xiaohongshu.com/explore/abc",
                published_at="2026-12-08",
            )
            sample_st = models.ConnectorStatus("justone_xhs", "ok", 1, 0, 1, 0.15, "[via social-fetch-mcp]")
            fake_brief = models.BriefPackage(
                project_id="demo",
                display_name="Demo Brand",
                issue_id="20261208-r1-test",
                round_label="R1",
                generated_at="2026-12-08T13:00:00+08:00",
                window_label="30d",
                scope_line="Scope",
                profile_rev="20261208-01",
                adjustment_banner="",
                executive_summary="Summary",
                delta_vs_previous="",
                findings=[],
                text_facts=[sample_fact],
                metric_facts=[],
                connector_statuses=[sample_st],
                active_guidelines=[],
            )
            with (
                patch.object(cli, "collect_via_mcp", return_value=([sample_fact], [], [sample_st])) as mcp_mock,
                patch.object(cli, "collect_all") as local_mock,
                patch.object(cli, "synthesize_brief", return_value=fake_brief),
            ):
                res = cli.run_issue(
                    "demo",
                    send_email=False,
                    publish_web=False,
                    poll_replies_first=False,
                    state_root=state_root,
                )
            mcp_mock.assert_called_once()
            local_mock.assert_not_called()
            run_log = json.loads((Path(res["local_dir"]) / "run_log.json").read_text(encoding="utf-8"))
            self.assertEqual(run_log["collection_mode"], "mcp")


if __name__ == "__main__":
    unittest.main()
