"""Bearer token authentication, role/scope enforcement, and per-key budget guardrails for social-fetch MCP."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_KEYS_FILE = Path.home() / ".config/automationhub/social_fetch_mcp_keys.json"
DEFAULT_KEY_USAGE_FILE = Path.home() / ".local/state/insightbot-adaptive/mcp_key_usage.jsonl"

DEFAULT_USER_SCOPES: tuple[str, ...] = ("read", "search", "item", "account")
DEFAULT_ADMIN_SCOPES: tuple[str, ...] = ("read", "search", "item", "account", "raw")

TOOL_REQUIRED_SCOPE: dict[str, str] = {
    "social_fetch_status": "read",
    "social_fetch_guide": "read",
    "social_fetch_catalog": "read",
    "social_fetch_search": "search",
    "social_fetch_item": "item",
    "social_fetch_account": "account",
    "social_fetch_raw": "raw",
}


class McpAuthError(Exception):
    """Raised when bearer authentication fails (HTTP 401)."""


class McpScopeError(Exception):
    """Raised when an authenticated key lacks the required tool scope (JSON-RPC -32003)."""


class McpBudgetError(Exception):
    """Raised when a call exceeds per-call or daily key budget (JSON-RPC -32004)."""


@dataclass(frozen=True)
class AuthPrincipal:
    key_id: str
    role: str
    scopes: frozenset[str]
    daily_budget_cny: float
    per_call_max_budget_cny: float
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def keys_file_path() -> Path:
    env_path = os.environ.get("SOCIAL_FETCH_MCP_KEYS_FILE", "").strip()
    return Path(env_path).expanduser() if env_path else DEFAULT_KEYS_FILE


def key_usage_file_path() -> Path:
    env_path = os.environ.get("SOCIAL_FETCH_MCP_USAGE_FILE", "").strip()
    return Path(env_path).expanduser() if env_path else DEFAULT_KEY_USAGE_FILE


def load_key_records(path: Path | None = None) -> list[dict[str, Any]]:
    """Load hashed API key records from disk + optional single-token env var."""
    records: list[dict[str, Any]] = []
    target = path or keys_file_path()
    if target.is_file():
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("keys"), list):
                records.extend(r for r in payload["keys"] if isinstance(r, dict))
        except Exception:
            pass

    env_token = os.environ.get("SOCIAL_FETCH_MCP_TOKEN", "").strip()
    if env_token:
        records.append(
            {
                "key_id": "env-admin",
                "token_sha256": hash_token(env_token),
                "role": "admin",
                "scopes": list(DEFAULT_ADMIN_SCOPES),
                "daily_budget_cny": float(os.environ.get("SOCIAL_FETCH_MCP_DAILY_BUDGET", "50.0")),
                "per_call_max_budget_cny": float(os.environ.get("SOCIAL_FETCH_MCP_PER_CALL_BUDGET", "10.0")),
                "enabled": True,
            }
        )
    return records


def verify_bearer_token(auth_header: str | None, *, keys_path: Path | None = None) -> AuthPrincipal:
    """Validate `Authorization: Bearer <token>` in constant time."""
    if not auth_header or not isinstance(auth_header, str):
        raise McpAuthError("Missing Authorization header (expected: Bearer <token>)")
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise McpAuthError("Invalid Authorization header format (expected: Bearer <token>)")
    candidate_hash = hash_token(parts[1].strip())

    records = load_key_records(keys_path)
    if not records:
        raise McpAuthError("No MCP API keys configured on server")

    matched: dict[str, Any] | None = None
    for rec in records:
        stored_hash = str(rec.get("token_sha256") or "").strip().lower()
        if stored_hash and hmac.compare_digest(candidate_hash, stored_hash):
            matched = rec
            break

    if matched is None:
        raise McpAuthError("Invalid bearer token")
    if not matched.get("enabled", True):
        raise McpAuthError(f"API key '{matched.get('key_id', 'unknown')}' is disabled")

    role = str(matched.get("role") or "user").strip().lower()
    raw_scopes = matched.get("scopes")
    if isinstance(raw_scopes, list) and raw_scopes:
        scopes = frozenset(str(s).strip().lower() for s in raw_scopes if str(s).strip())
    else:
        scopes = frozenset(DEFAULT_ADMIN_SCOPES if role == "admin" else DEFAULT_USER_SCOPES)

    return AuthPrincipal(
        key_id=str(matched.get("key_id") or "unnamed"),
        role=role,
        scopes=scopes,
        daily_budget_cny=float(matched.get("daily_budget_cny", 20.0)),
        per_call_max_budget_cny=float(matched.get("per_call_max_budget_cny", 5.0)),
        enabled=True,
    )


def local_stdio_principal() -> AuthPrincipal:
    """Trusted admin principal used exclusively for local stdio transport."""
    return AuthPrincipal(
        key_id="local-stdio",
        role="admin",
        scopes=frozenset(DEFAULT_ADMIN_SCOPES),
        daily_budget_cny=100.0,
        per_call_max_budget_cny=20.0,
        enabled=True,
    )


def check_tool_scope(principal: AuthPrincipal, tool_name: str) -> None:
    required = TOOL_REQUIRED_SCOPE.get(tool_name, "raw")
    if required not in principal.scopes:
        raise McpScopeError(
            f"API key '{principal.key_id}' (role={principal.role}) lacks required scope '{required}' for {tool_name}"
        )


def get_key_daily_spend(key_id: str, *, usage_path: Path | None = None) -> float:
    """Sum today's recorded CNY spend for a given key_id (Asia/Shanghai day)."""
    path = usage_path or key_usage_file_path()
    if not path.is_file():
        return 0.0
    today = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    total = 0.0
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("key_id") == key_id and str(rec.get("ts") or "").startswith(today):
                total += float(rec.get("est_cost_cny") or 0.0)
    except OSError:
        return 0.0
    return round(total, 4)


def record_key_spend(
    key_id: str,
    *,
    tool: str,
    est_cost_cny: float,
    ok: bool = True,
    usage_path: Path | None = None,
) -> None:
    path = usage_path or key_usage_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": dt.datetime.now(TZ).isoformat(timespec="seconds"),
            "key_id": key_id,
            "tool": tool,
            "est_cost_cny": round(float(est_cost_cny), 4),
            "ok": bool(ok),
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def check_budget_for_call(
    principal: AuthPrincipal,
    est_cost_cny: float,
    *,
    usage_path: Path | None = None,
) -> dict[str, float]:
    """Enforce per-call and daily CNY budget limits before executing a paid call."""
    cost = max(0.0, float(est_cost_cny))
    spent_today = get_key_daily_spend(principal.key_id, usage_path=usage_path)
    if cost > 0 and cost > principal.per_call_max_budget_cny:
        raise McpBudgetError(
            f"Estimated call cost ¥{cost:.2f} exceeds per-call limit ¥{principal.per_call_max_budget_cny:.2f} "
            f"for key '{principal.key_id}'"
        )
    if cost > 0 and (spent_today + cost) > principal.daily_budget_cny:
        raise McpBudgetError(
            f"Daily budget exceeded for key '{principal.key_id}': "
            f"spent ¥{spent_today:.2f} + est ¥{cost:.2f} > daily limit ¥{principal.daily_budget_cny:.2f}"
        )
    return {
        "spent_today_cny": spent_today,
        "daily_budget_cny": principal.daily_budget_cny,
        "remaining_today_cny": round(max(0.0, principal.daily_budget_cny - spent_today), 4),
    }


def generate_api_key(
    key_id: str,
    *,
    role: str = "user",
    daily_budget_cny: float = 20.0,
    per_call_max_budget_cny: float = 5.0,
    keys_path: Path | None = None,
) -> dict[str, Any]:
    """Generate a high-entropy bearer token and persist only its SHA-256 hash."""
    role_norm = role.strip().lower()
    if role_norm not in {"admin", "user"}:
        raise ValueError("role must be 'admin' or 'user'")
    raw_token = f"sf_{secrets.token_urlsafe(32)}"
    target = keys_path or keys_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if target.is_file():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("keys"), list):
                existing = [r for r in data["keys"] if isinstance(r, dict) and r.get("key_id") != key_id]
        except Exception:
            existing = []

    scopes = list(DEFAULT_ADMIN_SCOPES if role_norm == "admin" else DEFAULT_USER_SCOPES)
    record = {
        "key_id": key_id,
        "token_sha256": hash_token(raw_token),
        "role": role_norm,
        "scopes": scopes,
        "daily_budget_cny": float(daily_budget_cny),
        "per_call_max_budget_cny": float(per_call_max_budget_cny),
        "enabled": True,
        "created_at": dt.datetime.now(TZ).isoformat(timespec="seconds"),
    }
    existing.append(record)
    target.write_text(json.dumps({"keys": existing}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return {
        "key_id": key_id,
        "role": role_norm,
        "scopes": scopes,
        "token": raw_token,
        "keys_file": str(target),
        "note": "Save this token now — only its SHA-256 hash is stored on disk.",
    }
