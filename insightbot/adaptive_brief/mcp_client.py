"""Lightweight stdlib Streamable-HTTP MCP client for `adaptive_brief` -> `social-fetch-mcp`.

Allows scheduled project briefings (e.g. Sun Life) to execute paid social/commerce
collection through the authenticated `social-fetch-mcp` gateway so each project gets:
- Its own scoped Bearer token (no `raw` scope, no upstream vendor keys on client host)
- Per-project daily & per-call hard budget guardrails (`mcp_key_usage.jsonl`)
- Unified remote telemetry while keeping `web_search` and zero-cost `rss` local.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields as dataclass_fields
import json
import os
from typing import Any
import urllib.error
import urllib.request

from .adhoc import CONNECTOR_PRIMARY_ALIAS
from .connectors import collect_all
from .connectors_ext import load_vendor_key
from .models import ConnectorStatus, MetricFact, TextFact

DEFAULT_MCP_URL = "https://mika.wang/social-fetch-mcp/mcp"
DEFAULT_MCP_TOKEN_ENV = "SOCIAL_FETCH_MCP_TOKEN"
LOCAL_ONLY_CONNECTORS: frozenset[str] = frozenset({"web_search", "rss", "qiangua", "xiaoyuzhou_podcast", "book_pool"})

_TIME_FILTER_DAYS: dict[str, int] = {
    "ONE_DAY": 1,
    "ONE_WEEK": 7,
    "ONE_MONTH": 30,
    "HALF_YEAR": 180,
}

_TEXT_FACT_FIELDS = {f.name for f in dataclass_fields(TextFact)}
_METRIC_FACT_FIELDS = {f.name for f in dataclass_fields(MetricFact)}
_CONN_STATUS_FIELDS = {f.name for f in dataclass_fields(ConnectorStatus)}


class McpClientError(RuntimeError):
    """Raised when an MCP HTTP or JSON-RPC call fails."""

    def __init__(self, message: str, *, code: int | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def resolve_mcp_token(mcp_cfg: dict[str, Any] | None = None) -> str:
    """Resolve MCP Bearer token from env or `~/.config/automationhub/vendors.env` (never plaintext YAML)."""
    cfg = mcp_cfg or {}
    env_name = str(cfg.get("token_env") or DEFAULT_MCP_TOKEN_ENV).strip() or DEFAULT_MCP_TOKEN_ENV
    tok = load_vendor_key(env_name)
    if tok:
        return tok
    if env_name != DEFAULT_MCP_TOKEN_ENV:
        return load_vendor_key(DEFAULT_MCP_TOKEN_ENV)
    return ""


class SocialFetchMcpClient:
    """Zero-dependency JSON-RPC 2.0 client for `social-fetch-mcp` Streamable HTTP."""

    def __init__(self, url: str, token: str, *, timeout: int = 120) -> None:
        self.url = url.strip()
        self.token = token.strip()
        self.timeout = int(timeout)
        self._req_id = 0
        self._session_id: str | None = None

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._req_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
        if params is not None:
            payload["params"] = params
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "InsightBot-AdaptiveBrief-MCPClient/1.0",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:240]
            raise McpClientError(f"MCP HTTP {exc.code}: {detail}", http_status=exc.code) from exc
        except Exception as exc:
            raise McpClientError(f"MCP transport error: {type(exc).__name__}: {exc}") from exc

        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise McpClientError(f"Invalid JSON-RPC response: {exc.msg}") from exc

        if isinstance(body, dict) and body.get("error"):
            err = body["error"]
            raise McpClientError(
                f"MCP JSON-RPC {err.get('code')}: {err.get('message')}",
                code=int(err["code"]) if isinstance(err.get("code"), int) else None,
            )
        result = body.get("result") if isinstance(body, dict) else None
        if not isinstance(result, dict):
            raise McpClientError("Missing JSON-RPC result object")
        return result

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            content = result.get("content") or []
            msg = content[0].get("text") if content and isinstance(content[0], dict) else "MCP tool error"
            raise McpClientError(f"MCP tool '{name}' failed: {str(msg)[:240]}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
            parsed = json.loads(content[0]["text"])
            if isinstance(parsed, dict):
                return parsed
        raise McpClientError(f"MCP tool '{name}' returned no structured payload")

    def status(self) -> dict[str, Any]:
        return self.call_tool("social_fetch_status", {})


def _connector_to_mcp_args(
    topic: str,
    cname: str,
    cfg: dict[str, Any],
    *,
    exclude_urls: set[str] | None = None,
    default_max_budget: float | None = None,
) -> dict[str, Any]:
    keywords = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
    if cname == "justone_commerce" and isinstance(cfg.get("platforms"), list) and cfg["platforms"]:
        platforms = [str(p).strip().lower() for p in cfg["platforms"] if str(p).strip()]
    else:
        platforms = [CONNECTOR_PRIMARY_ALIAS.get(cname, cname)]

    max_calls_raw = cfg.get("max_search_calls") or cfg.get("max_keywords") or len(keywords) or 2
    max_calls = max(1, min(10, int(max_calls_raw)))

    args: dict[str, Any] = {
        "topic": topic,
        "keywords": keywords or [topic],
        "platforms": platforms,
        "max_calls": max_calls,
        "sort": str(cfg.get("sort") or "general"),
        "no_detail": bool(cfg.get("no_detail", False)),
        "skip_volume": bool(cfg.get("skip_volume", False)),
        "dry_run": False,
    }
    if cfg.get("days") is not None:
        args["days"] = max(1, int(cfg["days"]))
    elif cfg.get("time_filter"):
        mapped = _TIME_FILTER_DAYS.get(str(cfg["time_filter"]).strip().upper())
        if mapped:
            args["days"] = mapped
    if cfg.get("max_detail_calls") is not None:
        args["max_detail"] = max(0, min(10, int(cfg["max_detail_calls"])))
    if cfg.get("max_comment_calls") is not None:
        args["max_comments"] = max(0, min(10, int(cfg["max_comment_calls"])))
    if exclude_urls:
        args["exclude_urls"] = sorted(exclude_urls)
    budget = cfg.get("max_budget", default_max_budget)
    if budget is not None:
        args["max_budget"] = float(budget)
    return args


def _deserialize_facts(payload: dict[str, Any]) -> tuple[list[TextFact], list[MetricFact], list[ConnectorStatus]]:
    fp = payload.get("facts_payload") if isinstance(payload.get("facts_payload"), dict) else {}
    t_facts: list[TextFact] = []
    for raw in fp.get("text_facts") or []:
        if isinstance(raw, dict):
            cleaned = {k: v for k, v in raw.items() if k in _TEXT_FACT_FIELDS}
            if {"fact_id", "connector", "source_name", "title", "content", "content_level", "url", "published_at"} <= cleaned.keys():
                t_facts.append(TextFact(**cleaned))
    m_facts: list[MetricFact] = []
    for raw in fp.get("metric_facts") or []:
        if isinstance(raw, dict):
            cleaned = {k: v for k, v in raw.items() if k in _METRIC_FACT_FIELDS}
            if {"metric_id", "connector", "title", "window", "methodology", "columns", "rows"} <= cleaned.keys():
                m_facts.append(MetricFact(**cleaned))
    statuses: list[ConnectorStatus] = []
    for raw in payload.get("connector_statuses") or []:
        if isinstance(raw, dict):
            cleaned = {k: v for k, v in raw.items() if k in _CONN_STATUS_FIELDS}
            if {"connector", "status"} <= cleaned.keys():
                st = ConnectorStatus(**cleaned)
                st.note = f"{st.note} [via social-fetch-mcp]".strip()
                statuses.append(st)
    return t_facts, m_facts, statuses


def collect_via_mcp(
    profile: dict[str, Any],
    *,
    exclude_urls: set[str] | None = None,
    client: SocialFetchMcpClient | None = None,
) -> tuple[list[TextFact], list[MetricFact], list[ConnectorStatus]]:
    """Collect local-only sources locally and route paid social/commerce connectors via `social-fetch-mcp`."""
    connectors_cfg = profile.get("connectors") or {}
    ordered_names = list(connectors_cfg.keys())
    collection_cfg = profile.get("collection") or {}
    mcp_cfg = collection_cfg.get("mcp") if isinstance(collection_cfg.get("mcp"), dict) else {}

    mcp_url = str(mcp_cfg.get("url") or os.environ.get("SOCIAL_FETCH_MCP_URL") or DEFAULT_MCP_URL).strip()
    timeout = int(mcp_cfg.get("timeout", 120))
    fallback_to_local = bool(mcp_cfg.get("fallback_to_local", False))
    default_budget = mcp_cfg.get("per_connector_max_budget")
    topic = str((profile.get("semantic") or {}).get("brand") or profile.get("display_name") or profile.get("project_id") or "brief").strip()

    local_names = [n for n in ordered_names if n in LOCAL_ONLY_CONNECTORS]
    remote_names = [n for n in ordered_names if n not in LOCAL_ONLY_CONNECTORS]

    per_connector: dict[str, tuple[list[TextFact], list[MetricFact], list[ConnectorStatus]]] = {}

    # 1. Run local-only connectors (web_search, rss, frozen qiangua) locally
    if local_names:
        local_profile = {
            **profile,
            "connectors": {n: connectors_cfg[n] for n in local_names},
        }
        l_facts, l_metrics, l_statuses = collect_all(local_profile, exclude_urls=exclude_urls)
        for n in local_names:
            per_connector[n] = (
                [f for f in l_facts if f.connector == n],
                [m for m in l_metrics if m.connector == n],
                [s for s in l_statuses if s.connector == n],
            )

    # 2. Run paid social/commerce connectors via authenticated `social-fetch-mcp`
    enabled_remote = [n for n in remote_names if (connectors_cfg.get(n) or {}).get("enabled", False)]
    for n in remote_names:
        if n not in enabled_remote:
            per_connector[n] = ([], [], [ConnectorStatus(n, "skipped", note="disabled in profile")])

    if enabled_remote:
        token = client.token if client is not None else resolve_mcp_token(mcp_cfg)
        if not token:
            env_hint = str(mcp_cfg.get("token_env") or DEFAULT_MCP_TOKEN_ENV)
            for n in enabled_remote:
                per_connector[n] = (
                    [],
                    [],
                    [ConnectorStatus(n, "failed", note=f"MCP token missing ({env_hint}) [via social-fetch-mcp]")],
                )
        else:
            def _run_remote(cname: str) -> tuple[str, list[TextFact], list[MetricFact], list[ConnectorStatus]]:
                cfg = connectors_cfg.get(cname) or {}
                call_client = client if client is not None else SocialFetchMcpClient(mcp_url, token, timeout=timeout)
                args = _connector_to_mcp_args(
                    topic,
                    cname,
                    cfg,
                    exclude_urls=exclude_urls,
                    default_max_budget=float(default_budget) if default_budget is not None else None,
                )
                try:
                    payload = call_client.call_tool("social_fetch_search", args)
                    tf, mf, sts = _deserialize_facts(payload)
                    if not sts:
                        sts = [ConnectorStatus(cname, "ok" if tf else "partial", len(tf), len(mf), note="[via social-fetch-mcp]")]
                    return cname, tf, mf, sts
                except Exception as exc:
                    if fallback_to_local:
                        fb_profile = {**profile, "connectors": {cname: cfg}}
                        fb_f, fb_m, fb_st = collect_all(fb_profile, exclude_urls=exclude_urls)
                        for s in fb_st:
                            s.note = f"{s.note} [mcp fallback: {type(exc).__name__}]".strip()
                        return cname, fb_f, fb_m, fb_st
                    return cname, [], [], [ConnectorStatus(cname, "failed", note=f"{exc} [via social-fetch-mcp]")]

            with ThreadPoolExecutor(max_workers=max(1, min(4, len(enabled_remote)))) as pool:
                for cname, tf, mf, sts in pool.map(_run_remote, enabled_remote):
                    per_connector[cname] = (tf, mf, sts)

    # 3. Deterministic sequential re-numbering matching `collect_all`
    all_facts: list[TextFact] = []
    all_metrics: list[MetricFact] = []
    all_statuses: list[ConnectorStatus] = []
    next_f = 1
    next_m = 1
    for n in ordered_names:
        tf, mf, sts = per_connector.get(n, ([], [], []))
        for f in tf:
            f.fact_id = f"F{next_f:03d}"
            all_facts.append(f)
            next_f += 1
        for m in mf:
            m.metric_id = f"M{next_m:03d}"
            all_metrics.append(m)
            next_m += 1
        all_statuses.extend(sts)

    return all_facts, all_metrics, all_statuses
