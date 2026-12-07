"""Unit & integration tests for social-fetch MCP server and frozen Qiangua guardrail."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from insightbot.adaptive_brief import connectors, mcp_auth, mcp_server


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


if __name__ == "__main__":
    unittest.main()
