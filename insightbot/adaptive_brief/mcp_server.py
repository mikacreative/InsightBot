"""Dual-transport MCP server (`stdio` + authenticated Streamable HTTP) for `social-fetch`.

Supports:
- Local `stdio`: `social-fetch-mcp --transport stdio`
- Cross-machine Streamable HTTP (Tencent Cloud gateway ready):
  `social-fetch-mcp --transport streamable-http --host 127.0.0.1 --port 8765 --base-path /social-fetch-mcp`
- Key management: `social-fetch-mcp keygen --name mika-mac --role admin --daily-budget 20`
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
from typing import Any

from .mcp_auth import (
    AuthPrincipal,
    McpAuthError,
    McpBudgetError,
    McpScopeError,
    generate_api_key,
    load_key_records,
    local_stdio_principal,
    verify_bearer_token,
)
from .mcp_tools import execute_mcp_tool, list_mcp_tools

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "social-fetch-mcp", "version": "1.0.0"}


def handle_jsonrpc_message(
    message: dict[str, Any],
    *,
    principal: AuthPrincipal,
    usage_path: Path | None = None,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message. Returns None for notifications."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    msg_id = message.get("id")
    method = str(message.get("method") or "")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    # Notifications (no id) require no JSON-RPC response body
    if msg_id is None and method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": list_mcp_tools(principal)},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            payload = execute_mcp_tool(tool_name, arguments, principal=principal, usage_path=usage_path)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }
        except McpScopeError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32003, "message": str(exc)}}
        except McpBudgetError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32004, "message": str(exc)}}
        except ValueError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def run_stdio_server() -> int:
    principal = local_stdio_principal()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc.msg}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc_message(msg, principal=principal)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def build_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    base_path: str = "/social-fetch-mcp",
    *,
    keys_path: Path | None = None,
    usage_path: Path | None = None,
) -> ThreadingHTTPServer:
    prefix = "/" + base_path.strip("/") if base_path.strip("/") else ""
    health_paths = {"/healthz", f"{prefix}/healthz"} if prefix else {"/healthz"}
    mcp_paths = {"/mcp", prefix, f"{prefix}/", f"{prefix}/mcp"} if prefix else {"/", "/mcp"}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover - quiet server logs
            sys.stderr.write(f"[social-fetch-mcp] {self.address_string()} - {fmt % args}\n")

        def _send_json(self, status: int, body: dict[str, Any] | None, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in health_paths:
                self._send_json(200, {"status": "ok", "service": SERVER_INFO["name"], "version": SERVER_INFO["version"]})
                return
            self._send_json(404, {"error": "not_found"})

        def do_DELETE(self) -> None:
            # MCP Streamable HTTP session termination
            path = self.path.split("?", 1)[0]
            if path not in mcp_paths:
                self._send_json(404, {"error": "not_found"})
                return
            try:
                verify_bearer_token(self.headers.get("Authorization"), keys_path=keys_path)
            except McpAuthError as exc:
                self._send_json(401, {"error": str(exc)}, {"WWW-Authenticate": "Bearer"})
                return
            self._send_json(204, None)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path not in mcp_paths:
                self._send_json(404, {"error": "not_found"})
                return
            try:
                principal = verify_bearer_token(self.headers.get("Authorization"), keys_path=keys_path)
            except McpAuthError as exc:
                self._send_json(401, {"error": str(exc)}, {"WWW-Authenticate": "Bearer"})
                return

            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length)
                msg = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Invalid JSON: {exc}"}})
                return

            session_id = self.headers.get("Mcp-Session-Id") or f"sf-{secrets.token_hex(8)}"
            resp = handle_jsonrpc_message(msg, principal=principal, usage_path=usage_path)
            if resp is None:
                self._send_json(202, None, {"Mcp-Session-Id": session_id})
                return
            self._send_json(200, resp, {"Mcp-Session-Id": session_id})

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="social-fetch-mcp", description="social-fetch dual-transport MCP Server")
    sub = parser.add_subparsers(dest="subcmd")

    p_kg = sub.add_parser("keygen", help="生成新的 MCP Bearer Token 并写入 SHA-256 哈希配置")
    p_kg.add_argument("--name", required=True, help="Key 标识，如 mika-mac / mika-win")
    p_kg.add_argument("--role", default="user", choices=["admin", "user"], help="角色：admin 含 raw 权限，user 仅常规取数")
    p_kg.add_argument("--daily-budget", type=float, default=20.0, help="每日预算上限（CNY）")
    p_kg.add_argument("--per-call-budget", type=float, default=5.0, help="单次调用预算上限（CNY）")

    parser.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http"])
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址（默认 127.0.0.1，适配腾讯云共享网关）")
    parser.add_argument("--port", type=int, default=8765, help="HTTP 监听端口（默认 8765）")
    parser.add_argument("--base-path", default="/social-fetch-mcp", help="网关路径前缀（默认 /social-fetch-mcp）")

    args = parser.parse_args(argv)
    if args.subcmd == "keygen":
        res = generate_api_key(
            args.name,
            role=args.role,
            daily_budget_cny=args.daily_budget,
            per_call_max_budget_cny=args.per_call_budget,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.transport == "stdio":
        return run_stdio_server()

    if not load_key_records():
        sys.stderr.write(
            "[social-fetch-mcp] Refusing to start streamable-http without API keys.\n"
            "Run `social-fetch-mcp keygen --name mika-admin --role admin` or set SOCIAL_FETCH_MCP_TOKEN.\n"
        )
        return 2

    httpd = build_http_server(host=args.host, port=args.port, base_path=args.base_path)
    sys.stderr.write(
        f"[social-fetch-mcp] Listening on http://{args.host}:{args.port}{args.base_path}/mcp "
        f"(healthz: {args.base_path}/healthz)\n"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
