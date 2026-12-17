"""Independent authentication, tenant-scoped RBAC, rate limiting, and audit log for Content Studio.

Uses completely separate runtime files from Control Tower:
- ~/.config/automationhub/content_studio_users.json (chmod 600)
- ~/.config/automationhub/content_studio_secret.key (chmod 600)
- ~/.local/state/insightbot-content-studio/audit_log.jsonl (chmod 600)
- Session cookie: cs_session (path=/studio)
"""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
VALID_ROLES: frozenset[str] = frozenset({"admin", "editor"})
VALID_USERNAME_RE = re.compile(r"^[a-z0-9@._+-]{1,128}$")
SESSION_COOKIE_NAME = "cs_session"
SESSION_COOKIE_PATH = "/studio"
CSRF_HEADER_NAME = "x-content-studio-csrf"
DEFAULT_SESSION_TTL_SECONDS = 7 * 24 * 3600

DEFAULT_USERS_FILE = Path.home() / ".config/automationhub/content_studio_users.json"
DEFAULT_SECRET_FILE = Path.home() / ".config/automationhub/content_studio_secret.key"
DEFAULT_AUDIT_FILE = Path.home() / ".local/state/insightbot-content-studio/audit_log.jsonl"


def now_cst_iso() -> str:
    return dt.datetime.now(TZ).isoformat(timespec="seconds")


@dataclass(frozen=True)
class StudioUser:
    username: str
    display_name: str
    role: str  # admin | editor
    allowed_tenants: tuple[str, ...] = field(default_factory=tuple)
    enabled: bool = True

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "allowed_tenants": list(self.allowed_tenants),
            "enabled": self.enabled,
        }


def can_access_tenant(user: StudioUser, tenant_id: str) -> bool:
    """Strictly verify whether ``user`` is allowed to access ``tenant_id``."""
    if not user.enabled or not tenant_id:
        return False
    norm = tenant_id.strip().lower()
    allowed = {t.strip().lower() for t in user.allowed_tenants if t.strip()}
    if "*" in allowed:
        return True
    if user.role == "admin" and not allowed:
        return True
    return norm in allowed


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Hash a password with Python stdlib scrypt + 16-byte random salt."""
    if not password or len(password) < 6:
        raise ValueError("Password must be at least 6 characters")
    s = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=s, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${s.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify password against stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
    return hmac.compare_digest(dk, expected)


def _write_json_600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class StudioUserStore:
    """Local chmod-600 JSON user registry scoped exclusively to Content Studio."""

    def __init__(self, path: Path | None = None) -> None:
        env_path = os.environ.get("CONTENT_STUDIO_USERS_FILE", "").strip()
        self.path = path or (Path(env_path).expanduser() if env_path else DEFAULT_USERS_FILE)

    def _load_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"users": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("users"), list):
                return data
        except Exception:
            pass
        return {"users": []}

    def _normalize_username(self, username: str) -> str:
        uname = (username or "").strip().lower()
        if not uname:
            raise ValueError("Username cannot be empty")
        if not VALID_USERNAME_RE.fullmatch(uname):
            raise ValueError("Username must contain only letters, digits, or @ . _ + - (max 128 chars)")
        return uname

    def _to_user(self, rec: dict[str, Any]) -> StudioUser:
        role = str(rec.get("role") or "editor").strip().lower()
        if role not in VALID_ROLES:
            role = "editor"
        allowed = tuple(str(x).strip().lower() for x in (rec.get("allowed_tenants") or []) if str(x).strip())
        uname = str(rec["username"]).strip().lower()
        return StudioUser(
            username=uname,
            display_name=str(rec.get("display_name") or uname).strip(),
            role=role,
            allowed_tenants=allowed,
            enabled=bool(rec.get("enabled", True)),
        )

    def list_users(self) -> list[StudioUser]:
        out: list[StudioUser] = []
        for rec in self._load_raw().get("users") or []:
            if isinstance(rec, dict) and rec.get("username"):
                out.append(self._to_user(rec))
        return out

    def get_record(self, username: str) -> dict[str, Any] | None:
        norm = username.strip().lower()
        for rec in self._load_raw().get("users") or []:
            if isinstance(rec, dict) and str(rec.get("username") or "").strip().lower() == norm:
                return rec
        return None

    def get_user(self, username: str) -> StudioUser | None:
        rec = self.get_record(username)
        if not rec or not rec.get("enabled", True):
            return None
        return self._to_user(rec)

    def authenticate(self, username: str, password: str) -> StudioUser | None:
        rec = self.get_record(username)
        if not rec or not rec.get("enabled", True):
            return None
        if not verify_password(password, str(rec.get("password_hash") or "")):
            return None
        return self._to_user(rec)

    def upsert_user(
        self,
        username: str,
        *,
        password: str | None = None,
        role: str = "editor",
        display_name: str | None = None,
        allowed_tenants: list[str] | None = None,
        enabled: bool = True,
    ) -> StudioUser:
        uname = self._normalize_username(username)
        role_norm = role.strip().lower()
        if role_norm not in VALID_ROLES:
            raise ValueError(f"Invalid role {role!r}; expected one of {sorted(VALID_ROLES)}")

        data = self._load_raw()
        users: list[dict[str, Any]] = [u for u in (data.get("users") or []) if isinstance(u, dict)]
        existing_idx = next(
            (i for i, u in enumerate(users) if str(u.get("username") or "").strip().lower() == uname),
            None,
        )
        now = now_cst_iso()
        if existing_idx is not None:
            rec = dict(users[existing_idx])
            rec["username"] = uname
            if password is not None:
                rec["password_hash"] = hash_password(password)
            rec["role"] = role_norm
            if display_name is not None:
                rec["display_name"] = display_name.strip() or uname
            if allowed_tenants is not None:
                rec["allowed_tenants"] = [str(t).strip().lower() for t in allowed_tenants if str(t).strip()]
            elif role_norm == "admin" and not rec.get("allowed_tenants"):
                rec["allowed_tenants"] = ["*"]
            rec["enabled"] = bool(enabled)
            rec["updated_at"] = now
            users[existing_idx] = rec
        else:
            if password is None:
                raise ValueError("Password is required when creating a new user")
            tenants_list = (
                [str(t).strip().lower() for t in allowed_tenants if str(t).strip()]
                if allowed_tenants is not None
                else (["*"] if role_norm == "admin" else [])
            )
            users.append(
                {
                    "username": uname,
                    "display_name": (display_name or uname).strip(),
                    "role": role_norm,
                    "allowed_tenants": tenants_list,
                    "enabled": bool(enabled),
                    "password_hash": hash_password(password),
                    "created_at": now,
                    "updated_at": now,
                }
            )
        _write_json_600(self.path, {"users": users})
        user = self.get_user(uname)
        if user is None:
            return StudioUser(uname, (display_name or uname).strip(), role_norm, tuple(allowed_tenants or ()), enabled=False)
        return user

    def set_enabled(self, username: str, enabled: bool) -> bool:
        data = self._load_raw()
        users = [u for u in (data.get("users") or []) if isinstance(u, dict)]
        norm = username.strip().lower()
        found = False
        for rec in users:
            if str(rec.get("username") or "").strip().lower() == norm:
                rec["enabled"] = bool(enabled)
                rec["updated_at"] = now_cst_iso()
                found = True
                break
        if found:
            _write_json_600(self.path, {"users": users})
        return found

    def delete_user(self, username: str) -> bool:
        """Permanently remove a user record from content_studio_users.json."""
        norm = (username or "").strip().lower()
        if not norm:
            return False
        data = self._load_raw()
        users = [u for u in (data.get("users") or []) if isinstance(u, dict)]
        remaining = [u for u in users if str(u.get("username") or "").strip().lower() != norm]
        if len(remaining) == len(users):
            return False
        _write_json_600(self.path, {"users": remaining})
        return True


class StudioSessionManager:
    """Stateless HMAC-SHA256 signed session tokens backed by chmod-600 secret."""

    def __init__(self, secret_path: Path | None = None, *, ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS) -> None:
        env_path = os.environ.get("CONTENT_STUDIO_SECRET_FILE", "").strip()
        self.secret_path = secret_path or (Path(env_path).expanduser() if env_path else DEFAULT_SECRET_FILE)
        self.ttl_seconds = int(ttl_seconds)
        self._secret_bytes: bytes | None = None

    def _get_secret(self) -> bytes:
        if self._secret_bytes is not None:
            return self._secret_bytes
        env_secret = os.environ.get("CONTENT_STUDIO_SECRET", "").strip()
        if env_secret:
            self._secret_bytes = env_secret.encode("utf-8")
            return self._secret_bytes
        if self.secret_path.is_file():
            raw = self.secret_path.read_text(encoding="utf-8").strip()
            if raw:
                self._secret_bytes = raw.encode("utf-8")
                return self._secret_bytes
        self.secret_path.parent.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_urlsafe(48)
        tmp = self.secret_path.with_suffix(".key.tmp")
        tmp.write_text(generated + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.secret_path)
        self._secret_bytes = generated.encode("utf-8")
        return self._secret_bytes

    def issue(self, username: str) -> str:
        now_ts = int(time.time())
        payload = {"u": username, "iat": now_ts, "exp": now_ts + self.ttl_seconds}
        b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(self._get_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    def verify(self, token: str | None) -> str | None:
        if not token or "." not in token:
            return None
        b64, _, sig = token.partition(".")
        if not b64 or not sig:
            return None
        expected = hmac.new(self._get_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * (-len(b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict) or not payload.get("u"):
            return None
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
        return str(payload["u"])


class LoginRateLimiter:
    """In-memory per-IP sliding window rate limiter for login attempts."""

    def __init__(self, *, max_failures: int = 10, window_seconds: int = 900) -> None:
        self.max_failures = int(max_failures)
        self.window_seconds = int(window_seconds)
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._failures[ip]
        cutoff = now - self.window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def is_blocked(self, ip: str) -> bool:
        return len(self._prune(ip, time.monotonic())) >= self.max_failures

    def record_failure(self, ip: str) -> None:
        q = self._prune(ip, time.monotonic())
        q.append(time.monotonic())

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)


class StudioAuditLogger:
    """Append-only chmod-600 JSONL audit trail for Content Studio actions."""

    def __init__(self, path: Path | None = None) -> None:
        env_path = os.environ.get("CONTENT_STUDIO_AUDIT_FILE", "").strip()
        self.path = path or (Path(env_path).expanduser() if env_path else DEFAULT_AUDIT_FILE)

    def record(
        self,
        *,
        actor: str,
        role: str,
        tenant_id: str,
        action: str,
        target: str = "",
        ok: bool = True,
        ip: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        entry = {
            "ts": now_cst_iso(),
            "actor": actor,
            "role": role,
            "tenant_id": tenant_id,
            "action": action,
            "target": target,
            "ok": bool(ok),
            "ip": ip,
            "note": note,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return entry

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
        return list(reversed(rows[-max(1, limit) :]))
