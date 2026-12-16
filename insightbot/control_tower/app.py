"""FastAPI Control Tower replacing Streamlit at /insightbot/."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import __version__
from .adapters import ControlConfig, ControlRegistry
from .auth import (
    AuditLogger,
    LoginRateLimiter,
    SESSION_COOKIE_NAME,
    SessionManager,
    UserPrincipal,
    UserStore,
    can_control_task,
    can_run_now,
    can_view_admin_ops,
    can_view_task,
)

STATIC_UI_PATH = Path(__file__).resolve().parent / "static" / "ui.html"


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ToggleRequest(BaseModel):
    enabled: bool


class ScheduleUpdateRequest(BaseModel):
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    days_of_week: list[int] | None = None
    monthly_first_monday_edition: str | None = None


class FeedbackTriageRequest(BaseModel):
    queue: str
    index: int = Field(ge=0)
    decision: str


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",")[0].strip()
    xri = request.headers.get("x-real-ip", "").strip()
    if xri:
        return xri
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").strip().lower()
    if proto:
        return proto == "https"
    return request.url.scheme == "https"


def _require_csrf(request: Request) -> None:
    if request.headers.get("x-control-tower-csrf", "").strip() != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing CSRF header")


def create_app(
    *,
    config: ControlConfig | None = None,
    user_store: UserStore | None = None,
    sessions: SessionManager | None = None,
    audit: AuditLogger | None = None,
    rate_limiter: LoginRateLimiter | None = None,
    base_path: str | None = None,
) -> FastAPI:
    raw_base = base_path if base_path is not None else os.environ.get("CONTROL_TOWER_BASE_PATH", "/insightbot")
    bp = "/" + raw_base.strip("/") if raw_base.strip("/") else ""

    cfg = config or ControlConfig(base_path=bp or "/insightbot")
    users = user_store or UserStore()
    sess = sessions or SessionManager()
    aud = audit or AuditLogger()
    limiter = rate_limiter or LoginRateLimiter()
    registry = ControlRegistry(cfg)

    app = FastAPI(title="InsightBot Control Tower", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.registry = registry
    app.state.users = users
    app.state.audit = aud

    def _current_user(request: Request) -> UserPrincipal:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = sess.verify(token)
        if not username:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        principal = users.get_principal(username)
        if not principal:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session invalid or user disabled")
        return principal

    def _render_ui() -> HTMLResponse:
        html_text = STATIC_UI_PATH.read_text(encoding="utf-8")
        html_text = html_text.replace("__BASE_PATH__", bp)
        return HTMLResponse(
            content=html_text,
            headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow, noarchive"},
        )

    # Root health compatibility for CI / localhost probe (`curl -I http://127.0.0.1:8501`)
    @app.api_route("/", methods=["GET", "HEAD"])
    def root_probe(request: Request) -> Response:
        if request.method == "HEAD":
            return Response(status_code=200)
        if bp:
            return RedirectResponse(url=f"{bp}/", status_code=302)
        return _render_ui()

    @app.get(f"{bp}/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "insightbot-control-tower", "version": __version__}

    @app.get(f"{bp}/api/public/summary")
    def public_summary() -> dict[str, Any]:
        """Unauthenticated sanitized status summary (name, brief overview, internal/external/both, traffic light)."""
        return registry.list_public_summary()

    @app.get(f"{bp}")
    def base_redirect() -> Response:
        if bp:
            return RedirectResponse(url=f"{bp}/", status_code=308)
        return _render_ui()

    @app.get(f"{bp}/")
    @app.get(f"{bp}/login")
    def ui_page() -> HTMLResponse:
        return _render_ui()

    # ---------------- Auth Endpoints ----------------

    @app.post(f"{bp}/api/auth/login")
    def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        _require_csrf(request)
        ip = _client_ip(request)
        if limiter.is_blocked(ip):
            aud.record(actor=body.username, role="unknown", action="login", target="session", ok=False, ip=ip, note="rate_limited")
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="登录尝试过于频繁，请 15 分钟后再试")

        principal = users.authenticate(body.username, body.password)
        if not principal:
            limiter.record_failure(ip)
            aud.record(actor=body.username, role="unknown", action="login", target="session", ok=False, ip=ip, note="invalid_credentials")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

        limiter.reset(ip)
        token = sess.issue(principal.username)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=sess.ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path=bp or "/",
        )
        aud.record(actor=principal.username, role=principal.role, action="login", target="session", ok=True, ip=ip)
        return {"ok": True, "user": principal.to_public_dict()}

    @app.post(f"{bp}/api/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, Any]:
        _require_csrf(request)
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = sess.verify(token) or "anonymous"
        response.delete_cookie(key=SESSION_COOKIE_NAME, path=bp or "/")
        aud.record(actor=username, role="session", action="logout", target="session", ok=True, ip=_client_ip(request))
        return {"ok": True}

    @app.get(f"{bp}/api/me")
    def me(user: UserPrincipal = Depends(_current_user)) -> dict[str, Any]:
        return {"user": user.to_public_dict(), "is_admin": can_view_admin_ops(user)}

    # ---------------- Overview & Read-Only Task Views ----------------

    @app.get(f"{bp}/api/overview")
    def overview(user: UserPrincipal = Depends(_current_user)) -> dict[str, Any]:
        tasks = registry.list_for_user(user)
        is_admin = can_view_admin_ops(user)
        active_count = sum(1 for t in tasks if t["enabled"])
        failed_count = sum(1 for t in tasks if t["last_status"] == "failed")
        pending_total = sum(int(t.get("pending_count") or 0) for t in tasks)
        cost_total: float | None = None
        if is_admin:
            cost_total = round(sum(float(t["cost_30d_cny"]) for t in tasks if t.get("cost_30d_cny") is not None), 3)
        return {
            "user": user.to_public_dict(),
            "is_admin": is_admin,
            "kpis": {
                "total_tasks": len(tasks),
                "active_tasks": active_count,
                "failed_tasks": failed_count,
                "pending_feedback": pending_total,
                "cost_30d_cny": cost_total,
            },
            "tasks": tasks,
        }

    @app.get(f"{bp}/api/tasks/{{uid}}")
    def task_detail(uid: str, user: UserPrincipal = Depends(_current_user)) -> dict[str, Any]:
        detail = registry.get_detail_for_user(uid, user)
        if detail is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在或无权查看")
        return detail

    # ---------------- Safe Control Actions (Zero-sudo, Role-guarded, Audited) ----------------

    @app.post(f"{bp}/api/tasks/{{uid}}/toggle")
    def toggle_task(
        uid: str,
        body: ToggleRequest,
        request: Request,
        user: UserPrincipal = Depends(_current_user),
    ) -> dict[str, Any]:
        _require_csrf(request)
        summary = registry.find_summary(uid)
        if summary is None or not can_view_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
        if not can_control_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色仅支持只读查看")

        prefix, _, key = uid.partition(":")
        try:
            if prefix == "rss":
                before, after = registry.rss.set_enabled(key, body.enabled)
            elif prefix == "adaptive":
                before, after = registry.adaptive.set_enabled(key, body.enabled)
            else:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该类型任务不支持网页启停")
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

        aud.record(
            actor=user.username,
            role=user.role,
            action="task_toggle",
            target=uid,
            before=before,
            after=after,
            ok=True,
            ip=_client_ip(request),
        )
        updated = registry.find_summary(uid)
        return {"ok": True, "task": registry.sanitize_summary(user, updated) if updated else None}

    @app.patch(f"{bp}/api/tasks/{{uid}}/schedule")
    def update_schedule(
        uid: str,
        body: ScheduleUpdateRequest,
        request: Request,
        user: UserPrincipal = Depends(_current_user),
    ) -> dict[str, Any]:
        _require_csrf(request)
        summary = registry.find_summary(uid)
        if summary is None or not can_view_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
        if not can_control_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色仅支持只读查看")

        if body.days_of_week is not None:
            for d in body.days_of_week:
                if d < 0 or d > 6:
                    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="days_of_week 仅允许 0-6")

        prefix, _, key = uid.partition(":")
        try:
            if prefix == "rss":
                before, after = registry.rss.update_schedule(
                    key,
                    hour=body.hour,
                    minute=body.minute,
                    days_of_week=body.days_of_week,
                )
            elif prefix == "adaptive":
                before, after = registry.adaptive.update_schedule(
                    key,
                    hour=body.hour,
                    minute=body.minute,
                    days_of_week=body.days_of_week,
                    monthly_first_monday_edition=body.monthly_first_monday_edition,
                )
            else:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该类型任务不支持网页修改排期")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

        aud.record(
            actor=user.username,
            role=user.role,
            action="task_schedule_update",
            target=uid,
            before=before,
            after=after,
            ok=True,
            ip=_client_ip(request),
        )
        updated = registry.find_summary(uid)
        return {"ok": True, "task": registry.sanitize_summary(user, updated) if updated else None}

    @app.post(f"{bp}/api/tasks/{{uid}}/feedback")
    def triage_feedback(
        uid: str,
        body: FeedbackTriageRequest,
        request: Request,
        user: UserPrincipal = Depends(_current_user),
    ) -> dict[str, Any]:
        _require_csrf(request)
        summary = registry.find_summary(uid)
        if summary is None or not can_view_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
        if not can_control_task(user, summary.uid, summary.project_key):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色无权处理反馈")
        prefix, _, key = uid.partition(":")
        if prefix != "adaptive":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="仅自适应简报支持反馈队列")
        try:
            before, after = registry.adaptive.triage_feedback(
                key,
                queue=body.queue,
                index=body.index,
                decision=body.decision,
            )
        except (ValueError, IndexError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        aud.record(
            actor=user.username,
            role=user.role,
            action="feedback_triage",
            target=f"{uid}:{body.queue}[{body.index}]",
            before=before,
            after=after,
            ok=True,
            ip=_client_ip(request),
        )
        return {"ok": True}

    @app.post(f"{bp}/api/tasks/{{uid}}/run-now")
    def run_now(
        uid: str,
        request: Request,
        user: UserPrincipal = Depends(_current_user),
    ) -> dict[str, Any]:
        _require_csrf(request)
        if not can_run_now(user):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="紧急补跑仅限 Admin 角色")
        summary = registry.find_summary(uid)
        if summary is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="任务不存在")
        prefix, _, key = uid.partition(":")
        if prefix == "rss":
            info = registry.rss.trigger_run_now(key)
        elif prefix == "adaptive":
            info = registry.adaptive.trigger_run_now(key)
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该类型任务不支持网页补跑")

        aud.record(
            actor=user.username,
            role=user.role,
            action="task_run_now",
            target=uid,
            after=info,
            ok=True,
            ip=_client_ip(request),
        )
        return {"ok": True, **info}

    # ---------------- Admin-Only Ops: MCP Budgets & Audit Log ----------------

    @app.get(f"{bp}/api/mcp/summary")
    def mcp_summary(user: UserPrincipal = Depends(_current_user)) -> dict[str, Any]:
        if not can_view_admin_ops(user):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅 Admin 可查看社媒数据网关配额")
        return registry.mcp.get_summary()

    @app.post(f"{bp}/api/mcp/keys/{{key_id}}/toggle")
    def mcp_toggle_key(
        key_id: str,
        body: ToggleRequest,
        request: Request,
        user: UserPrincipal = Depends(_current_user),
    ) -> dict[str, Any]:
        _require_csrf(request)
        if not can_view_admin_ops(user):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅 Admin 可开关 MCP Key")
        try:
            before, after = registry.mcp.toggle_key(key_id, body.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        aud.record(
            actor=user.username,
            role=user.role,
            action="mcp_key_toggle",
            target=key_id,
            before=before,
            after=after,
            ok=True,
            ip=_client_ip(request),
        )
        return {"ok": True, "summary": registry.mcp.get_summary()}

    @app.get(f"{bp}/api/audit")
    def audit_list(limit: int = 50, user: UserPrincipal = Depends(_current_user)) -> dict[str, Any]:
        if not can_view_admin_ops(user):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅 Admin 可查看审计日志")
        return {"entries": aud.recent(limit=min(200, max(1, limit)))}

    return app


app = create_app()
