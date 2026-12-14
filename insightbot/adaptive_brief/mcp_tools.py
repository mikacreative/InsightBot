"""Transport-agnostic MCP tool registry for `social-fetch` (Qiangua-First + multi-platform)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from .adhoc import list_connectors_status, run_adhoc
from .mcp_auth import (
    AuthPrincipal,
    check_budget_for_call,
    check_tool_scope,
    get_key_daily_spend,
    record_key_spend,
)
from .social_fetch import (
    build_agent_guide,
    filter_catalog,
    run_account,
    run_item,
    run_raw,
)


def list_mcp_tools(principal: AuthPrincipal | None = None) -> list[dict[str, Any]]:
    """Return MCP tool descriptors (filtered by principal scopes when provided)."""
    tools: list[dict[str, Any]] = [
        {
            "name": "social_fetch_status",
            "description": "零费用查看所有连接器就绪状态、参考单价，以及当前 API Key 今日预算余额。",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "social_fetch_guide",
            "description": "零费用获取 social-fetch 选源决策树与省预算规范。",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "social_fetch_catalog",
            "description": "零费用离线检索 4 家商业 vendor（JustOneAPI / Rnote / TikHub / 极致了）已验证端点与参考单价。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "vendor": {"type": "string", "description": "过滤供应商：justone / rnote / tikhub / jzl"},
                    "platform": {"type": "string", "description": "过滤平台：xhs / douyin / wechat / bili / weibo / jd / taobao / tiktok 等"},
                    "query": {"type": "string", "description": "路径或说明模糊检索词"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "social_fetch_search",
            "description": "多平台关键词检索（JustOneAPI / Rnote / TikHub / 极致了）。建议先传 dry_run=true 预估费用。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "分析主题或品牌名称"},
                    "keywords": {"type": "array", "items": {"type": "string"}, "description": "关键词列表（默认使用 topic）"},
                    "platforms": {"type": "array", "items": {"type": "string"}, "description": "平台短名列表，如 ['xhs', 'douyin', 'jzl']"},
                    "days": {"type": "integer", "description": "时间窗天数，如 7 / 30", "minimum": 1},
                    "sort": {"type": "string", "enum": ["general", "latest", "popular"], "default": "general"},
                    "max_calls": {"type": "integer", "default": 2, "minimum": 1, "maximum": 10},
                    "no_detail": {"type": "boolean", "default": False},
                    "max_detail": {"type": "integer", "minimum": 0, "maximum": 10, "description": "可选：正文详情抓取上限"},
                    "max_comments": {"type": "integer", "minimum": 0, "maximum": 10, "description": "可选：评论区抓取上限"},
                    "skip_volume": {"type": "boolean", "default": False},
                    "exclude_urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "已引用过的历史链接列表，采集时自动去重跳过",
                    },
                    "dry_run": {"type": "boolean", "default": False, "description": "仅预估费用，不发真实网络请求"},
                    "max_budget": {"type": "number", "description": "单次预算护栏（CNY）"},
                },
                "required": ["topic"],
                "additionalProperties": False,
            },
        },
        {
            "name": "social_fetch_item",
            "description": "深读指定帖子/视频/公众号文章 URL 或 ID（可选抓取评论）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "内容 URL 或平台 ID"},
                    "platform": {"type": "string", "description": "可选显式平台（xhs/douyin/bili/wechat/weibo 等）"},
                    "vendor": {"type": "string", "description": "可选指定 vendor（justone/rnote/jzl）"},
                    "with_comments": {"type": "boolean", "default": True},
                    "comment_sort": {"type": "string", "enum": ["latest", "normal", "like_count"], "default": "latest"},
                    "dry_run": {"type": "boolean", "default": False},
                    "max_budget": {"type": "number"},
                },
                "required": ["target"],
                "additionalProperties": False,
            },
        },
        {
            "name": "social_fetch_account",
            "description": "调研指定品牌官号或达人主页与近期内容，支持 find_only=true 先查账号 ID。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "账号名称（配合 find_only=true）或平台 ID"},
                    "platform": {"type": "string", "description": "平台：xhs/douyin/bili/weibo/wechat/jzl/tiktok/instagram/youtube/twitter"},
                    "find_only": {"type": "boolean", "default": False},
                    "with_posts": {"type": "boolean", "default": True},
                    "page": {"type": "integer", "default": 1, "minimum": 1},
                    "dry_run": {"type": "boolean", "default": False},
                    "max_budget": {"type": "number"},
                },
                "required": ["target", "platform"],
                "additionalProperties": False,
            },
        },
        {
            "name": "social_fetch_raw",
            "description": "【需 admin/raw 权限】直调 4 家付费 vendor（justone/tikhub/rnote/jzl）任意端点（如蒲公英、星图、微博热搜）。建议先 dry_run=true。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "vendor": {"type": "string", "enum": ["justone", "tikhub", "rnote", "jzl"]},
                    "endpoint": {"type": "string", "description": "接口路径，如 /api/weibo/hot-search/v1"},
                    "method": {"type": "string", "enum": ["GET", "POST", "POST_FORM"], "default": "GET"},
                    "params": {"type": "object", "description": "查询或表单参数对象"},
                    "json_body": {"type": "object", "description": "JSON 请求体（POST 时可选）"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["vendor", "endpoint"],
                "additionalProperties": False,
            },
        },
    ]
    if principal is None:
        return tools
    filtered: list[dict[str, Any]] = []
    for t in tools:
        try:
            check_tool_scope(principal, t["name"])
            filtered.append(t)
        except Exception:
            continue
    return filtered


def _read_bundle_summary(res: dict[str, Any]) -> dict[str, Any]:
    """Inline compact evidence_md and facts so remote MCP clients don't need server filesystem access."""
    out = dict(res)
    out_dir_str = res.get("out_dir")
    if isinstance(out_dir_str, str) and out_dir_str:
        out_dir = Path(out_dir_str)
        ev_file = out_dir / "evidence.md"
        facts_file = out_dir / "facts.json"
        if ev_file.is_file():
            out["evidence_markdown"] = ev_file.read_text(encoding="utf-8", errors="ignore")[:24000]
        if facts_file.is_file():
            try:
                out["facts_payload"] = json.loads(facts_file.read_text(encoding="utf-8"))
            except Exception:
                pass
    return out


def execute_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    principal: AuthPrincipal,
    usage_path: Path | None = None,
) -> dict[str, Any]:
    """Authorize, budget-check, execute, and audit a single social-fetch MCP tool call."""
    args = arguments if isinstance(arguments, dict) else {}
    check_tool_scope(principal, tool_name)

    if tool_name == "social_fetch_status":
        spent = get_key_daily_spend(principal.key_id, usage_path=usage_path)
        return {
            "connectors": list_connectors_status(),
            "key_budget": {
                "key_id": principal.key_id,
                "role": principal.role,
                "scopes": sorted(principal.scopes),
                "spent_today_cny": spent,
                "daily_budget_cny": principal.daily_budget_cny,
                "remaining_today_cny": round(max(0.0, principal.daily_budget_cny - spent), 4),
                "per_call_max_budget_cny": principal.per_call_max_budget_cny,
            },
        }

    if tool_name == "social_fetch_guide":
        return {"guide": build_agent_guide()}

    if tool_name == "social_fetch_catalog":
        rows = filter_catalog(
            vendor=args.get("vendor"),
            platform=args.get("platform"),
            query=args.get("query"),
        )
        return {"count": len(rows), "endpoints": rows}

    if tool_name == "social_fetch_search":
        topic = str(args.get("topic") or "").strip()
        if not topic:
            raise ValueError("topic is required")
        dry_run = bool(args.get("dry_run", False))
        kw = [str(k) for k in (args.get("keywords") or [])] or None
        plats = [str(p) for p in (args.get("platforms") or [])] or None
        exclude_urls = [str(u).strip() for u in (args.get("exclude_urls") or []) if str(u).strip()] or None
        max_detail = int(args["max_detail"]) if args.get("max_detail") is not None else None
        max_comments = int(args["max_comments"]) if args.get("max_comments") is not None else None
        req_max_budget = args.get("max_budget")

        # Pre-flight estimate for budget guard
        est = run_adhoc(
            topic,
            keywords=kw,
            connectors=plats,
            max_calls=int(args.get("max_calls", 2)),
            sort=str(args.get("sort", "general")),
            days=args.get("days"),
            no_detail=bool(args.get("no_detail", False)),
            max_detail=max_detail,
            max_comments=max_comments,
            skip_volume=bool(args.get("skip_volume", False)),
            exclude_urls=exclude_urls,
            dry_run=True,
        )
        if dry_run:
            return est
        est_cost = float(est.get("est_max_cost_cny") or 0.0)
        check_budget_for_call(principal, est_cost, usage_path=usage_path)
        effective_budget = min(
            principal.per_call_max_budget_cny,
            float(req_max_budget) if req_max_budget is not None else principal.per_call_max_budget_cny,
        )
        with tempfile.TemporaryDirectory(prefix="sf_mcp_") as tmpdir:
            res = run_adhoc(
                topic,
                keywords=kw,
                connectors=plats,
                max_calls=int(args.get("max_calls", 2)),
                sort=str(args.get("sort", "general")),
                days=args.get("days"),
                no_detail=bool(args.get("no_detail", False)),
                max_detail=max_detail,
                max_comments=max_comments,
                skip_volume=bool(args.get("skip_volume", False)),
                exclude_urls=exclude_urls,
                dry_run=False,
                max_budget=effective_budget,
                out_dir=Path(tmpdir),
            )
            conn_cost = sum(float(c.get("est_cost_rmb") or 0.0) for c in (res.get("connector_statuses") or []))
            actual_cost = round(float(res.get("est_cost_cny", conn_cost) or 0.0), 4)
            record_key_spend(principal.key_id, tool=tool_name, est_cost_cny=actual_cost, ok=True, usage_path=usage_path)
            return _read_bundle_summary(res)

    if tool_name == "social_fetch_item":
        target = str(args.get("target") or "").strip()
        if not target:
            raise ValueError("target is required")
        dry_run = bool(args.get("dry_run", False))
        est = run_item(
            target,
            platform=args.get("platform"),
            vendor=args.get("vendor"),
            with_comments=bool(args.get("with_comments", True)),
            comment_sort=str(args.get("comment_sort", "latest")),
            dry_run=True,
        )
        if dry_run:
            return est
        est_cost = float(est.get("est_max_cost_cny") or 0.0)
        check_budget_for_call(principal, est_cost, usage_path=usage_path)
        with tempfile.TemporaryDirectory(prefix="sf_mcp_") as tmpdir:
            res = run_item(
                target,
                platform=args.get("platform"),
                vendor=args.get("vendor"),
                with_comments=bool(args.get("with_comments", True)),
                comment_sort=str(args.get("comment_sort", "latest")),
                dry_run=False,
                max_budget=args.get("max_budget") or principal.per_call_max_budget_cny,
                out_dir=Path(tmpdir),
            )
            record_key_spend(principal.key_id, tool=tool_name, est_cost_cny=float(res.get("est_cost_cny", est_cost) or 0.0), ok=True, usage_path=usage_path)
            return _read_bundle_summary(res)

    if tool_name == "social_fetch_account":
        target = str(args.get("target") or "").strip()
        platform = str(args.get("platform") or "").strip()
        if not target or not platform:
            raise ValueError("target and platform are required")
        dry_run = bool(args.get("dry_run", False))
        est = run_account(
            target,
            platform=platform,
            find_only=bool(args.get("find_only", False)),
            with_posts=bool(args.get("with_posts", True)),
            page=int(args.get("page", 1)),
            dry_run=True,
        )
        if dry_run:
            return est
        est_cost = float(est.get("est_max_cost_cny") or 0.0)
        check_budget_for_call(principal, est_cost, usage_path=usage_path)
        with tempfile.TemporaryDirectory(prefix="sf_mcp_") as tmpdir:
            res = run_account(
                target,
                platform=platform,
                find_only=bool(args.get("find_only", False)),
                with_posts=bool(args.get("with_posts", True)),
                page=int(args.get("page", 1)),
                dry_run=False,
                max_budget=args.get("max_budget") or principal.per_call_max_budget_cny,
                out_dir=Path(tmpdir),
            )
            record_key_spend(principal.key_id, tool=tool_name, est_cost_cny=float(res.get("est_cost_cny", est_cost) or 0.0), ok=True, usage_path=usage_path)
            return _read_bundle_summary(res)

    if tool_name == "social_fetch_raw":
        vendor = str(args.get("vendor") or "").strip()
        endpoint = str(args.get("endpoint") or "").strip()
        if not vendor or not endpoint:
            raise ValueError("vendor and endpoint are required")
        method = str(args.get("method") or "GET").upper()
        kv_params = [f"{k}={v}" for k, v in (args.get("params") or {}).items()] if isinstance(args.get("params"), dict) else []
        json_str = json.dumps(args["json_body"], ensure_ascii=False) if isinstance(args.get("json_body"), dict) else None
        dry_run = bool(args.get("dry_run", False))
        est = run_raw(vendor, endpoint, method=method, kv_params=kv_params, json_str=json_str, dry_run=True)
        if dry_run:
            return est
        est_cost = float(est.get("est_cost_cny") or 0.15)
        check_budget_for_call(principal, est_cost, usage_path=usage_path)
        with tempfile.TemporaryDirectory(prefix="sf_mcp_") as tmpdir:
            res = run_raw(vendor, endpoint, method=method, kv_params=kv_params, json_str=json_str, dry_run=False, out_dir=Path(tmpdir))
            record_key_spend(principal.key_id, tool=tool_name, est_cost_cny=float(res.get("est_cost_cny", est_cost) or 0.0), ok=True, usage_path=usage_path)
            return res

    raise ValueError(f"Unknown MCP tool: {tool_name}")
