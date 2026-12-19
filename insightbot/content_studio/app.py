"""Multi-tenant FastAPI application for Content Studio (/studio/<tenant_id>/).

Topology (Option 3):
- Serves all configured tenants under /studio/{tenant_id}/
- 308 permanent redirect /sunlife-studio and /sunlife-studio/ -> /studio/sunlife/
- Strictly internal team auth (admin | editor), scoped to allowed_tenants
- ZERO public tenant listing API; unknown or unauthorized tenant returns HTTP 404
- Every response carries X-Robots-Tag: noindex, nofollow, noarchive
"""

from __future__ import annotations

import json
from pathlib import Path
import queue
import threading
from typing import Any, Callable, Iterator, Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from insightbot.adaptive_brief._llm import LLMError

from . import __version__
from .auth import (
    CSRF_HEADER_NAME,
    LoginRateLimiter,
    SESSION_COOKIE_NAME,
    SESSION_COOKIE_PATH,
    StudioAuditLogger,
    StudioSessionManager,
    StudioUser,
    StudioUserStore,
    can_access_tenant,
)
from .kb_loader import (
    build_external_brief_zip,
    claim_seed,
    find_deep_source,
    get_kb_status,
    load_deep_sources,
    load_seeds,
)
from .linters import get_linter
from .telemetry import CLIENT_ALLOWED_EVENTS, TelemetryStore
from .tenants import TenantConfig, TenantRegistry
from .workflows import LLMCaller, WorkflowEngine

STATIC_DIR = Path(__file__).resolve().parent / "static"
ALLOWED_STATIC_FILES: dict[str, str] = {
    "style.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
}


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class ClaimRequest(BaseModel):
    action: Literal["claim", "unclaim"] = "claim"
    note: str = Field(default="", max_length=240)


class LintRequest(BaseModel):
    text: str = Field(min_length=1, max_length=50000)
    source_text: str = Field(default="", max_length=50000)


class RefineRequest(BaseModel):
    current_draft: str = Field(min_length=1, max_length=50000)
    instruction: str = Field(min_length=1, max_length=2000)
    column: str = Field(default="", max_length=64)
    content_type: str = Field(default="刊物图文", max_length=64)
    source_context: str = Field(default="", max_length=50000)


class DeepSourceMineRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)


class TelemetryEventRequest(BaseModel):
    event: str = Field(min_length=1, max_length=32)
    column: str = Field(default="", max_length=32)
    content_type: str = Field(default="", max_length=32)
    source_id: str = Field(default="", max_length=96)
    source_kind: str = Field(default="", max_length=24)
    source_name: str = Field(default="", max_length=80)
    note_key: str = Field(default="", max_length=96)
    rule_ids: list[str] = Field(default_factory=list, max_length=12)
    copy_target: str = Field(default="", max_length=32)


class WorkflowRunRequest(BaseModel):
    # /angle
    source_text: str = Field(default="", max_length=50000)
    target_pillar: str = Field(default="", max_length=64)
    target_column: str = Field(default="", max_length=64)
    # /draft
    brief_text: str = Field(default="", max_length=50000)
    column: str = Field(default="", max_length=64)
    content_type: str = Field(default="刊物图文", max_length=64)
    pages: int = Field(default=6, ge=4, le=10)
    pillar: str = Field(default="", max_length=64)
    # /refine
    current_draft: str = Field(default="", max_length=50000)
    instruction: str = Field(default="", max_length=2000)
    # /qc
    draft_text: str = Field(default="", max_length=50000)
    review_gate: str = Field(default="成品送审", max_length=64)
    source_context: str = Field(default="", max_length=50000)
    # /interview
    interviewee_role: str = Field(default="精算师", max_length=64)
    topic: str = Field(default="", max_length=10000)


def _sse_frame(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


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
    if request.headers.get(CSRF_HEADER_NAME, "").strip() != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing CSRF header")


def create_app(
    *,
    registry: TenantRegistry | None = None,
    user_store: StudioUserStore | None = None,
    sessions: StudioSessionManager | None = None,
    audit: StudioAuditLogger | None = None,
    rate_limiter: LoginRateLimiter | None = None,
    llm_caller: LLMCaller | None = None,
    transcript_miner: Callable[..., dict[str, Any]] | None = None,
    telemetry_store: TelemetryStore | None = None,
) -> FastAPI:
    tenants = registry or TenantRegistry()
    users = user_store or StudioUserStore()
    sess = sessions or StudioSessionManager()
    aud = audit or StudioAuditLogger()
    limiter = rate_limiter or LoginRateLimiter()
    engine = WorkflowEngine(llm_caller=llm_caller)
    telemetry = telemetry_store or TelemetryStore()

    app = FastAPI(
        title="InsightBot Content Studio",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.tenants = tenants
    app.state.users = users
    app.state.sessions = sess
    app.state.audit = aud
    app.state.engine = engine
    app.state.telemetry = telemetry

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    def _try_current_user(request: Request) -> StudioUser | None:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = sess.verify(token)
        if not username:
            return None
        return users.get_user(username)

    def _require_tenant_access(request: Request, tenant_id: str) -> tuple[StudioUser, TenantConfig]:
        user = _try_current_user(request)
        if user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        tenant = tenants.get(tenant_id)
        if tenant is None or not can_access_tenant(user, tenant.tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return user, tenant

    def _render_index(tenant: TenantConfig, *, mode: Literal["app", "login"], user: StudioUser | None = None) -> HTMLResponse:
        html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        bootstrap = {
            "mode": mode,
            "tenant_id": tenant.tenant_id,
            "display_name": tenant.display_name,
            "subtitle": tenant.subtitle,
            "csrf_header": CSRF_HEADER_NAME,
            "base_path": f"/studio/{tenant.tenant_id}",
            "tenant": tenant.to_public_dict() if mode == "app" else {
                "tenant_id": tenant.tenant_id,
                "display_name": tenant.display_name,
                "subtitle": tenant.subtitle,
                "brand_accent": tenant.brand_accent,
                "brand_gold": tenant.brand_gold,
            },
            "user": user.to_public_dict() if user else None,
        }
        # Prevent </script> injection inside inline JSON bootstrap
        safe_json = json.dumps(bootstrap, ensure_ascii=False).replace("</", "<\\/")
        html_text = html_text.replace("__STUDIO_TITLE__", tenant.display_name)
        html_text = html_text.replace("__STUDIO_BOOTSTRAP_JSON__", safe_json)
        return HTMLResponse(
            content=html_text,
            headers={"Cache-Control": "no-store"},
        )

    # ---------------- Health & Branded Redirects (NO public tenant listing!) ----------------

    @app.get("/health")
    @app.get("/studio/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "content-studio", "version": __version__}

    @app.get("/sunlife-studio")
    @app.get("/sunlife-studio/")
    def sunlife_alias_redirect() -> RedirectResponse:
        return RedirectResponse(url="/studio/sunlife/", status_code=status.HTTP_308_PERMANENT_REDIRECT)

    @app.get("/studio/static/{filename}")
    def serve_static(filename: str) -> Response:
        content_type = ALLOWED_STATIC_FILES.get(filename)
        if not content_type:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        fp = STATIC_DIR / filename
        if not fp.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return Response(
            content=fp.read_bytes(),
            media_type=content_type,
            headers={"Cache-Control": "no-cache"},
        )

    # ---------------- Tenant UI Entrypoints ----------------

    @app.get("/studio/{tenant_id}")
    def tenant_slash_redirect(tenant_id: str, request: Request) -> Response:
        tenant = tenants.get(tenant_id)
        user = _try_current_user(request)
        if tenant is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        if user is not None and not can_access_tenant(user, tenant.tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return RedirectResponse(url=f"/studio/{tenant.tenant_id}/", status_code=status.HTTP_308_PERMANENT_REDIRECT)

    @app.get("/studio/{tenant_id}/login")
    def tenant_login_page(tenant_id: str, request: Request) -> Response:
        tenant = tenants.get(tenant_id)
        if tenant is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        user = _try_current_user(request)
        if user is not None and can_access_tenant(user, tenant.tenant_id):
            return RedirectResponse(url=f"/studio/{tenant.tenant_id}/", status_code=status.HTTP_302_FOUND)
        return _render_index(tenant, mode="login")

    @app.get("/studio/{tenant_id}/")
    def tenant_workbench_page(tenant_id: str, request: Request) -> Response:
        user = _try_current_user(request)
        tenant = tenants.get(tenant_id)
        if user is None:
            if tenant is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
            return RedirectResponse(url=f"/studio/{tenant.tenant_id}/login", status_code=status.HTTP_302_FOUND)
        if tenant is None or not can_access_tenant(user, tenant.tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
        return _render_index(tenant, mode="app", user=user)

    # ---------------- Auth Endpoints ----------------

    @app.post("/studio/{tenant_id}/api/auth/login")
    def login(tenant_id: str, body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        _require_csrf(request)
        tenant = tenants.get(tenant_id)
        if tenant is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

        ip = _client_ip(request)
        if limiter.is_blocked(ip):
            aud.record(
                actor=body.username,
                role="unknown",
                tenant_id=tenant.tenant_id,
                action="login",
                ok=False,
                ip=ip,
                note="rate_limited",
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="登录尝试过于频繁，请 15 分钟后再试",
            )

        user = users.authenticate(body.username, body.password)
        if not user:
            limiter.record_failure(ip)
            aud.record(
                actor=body.username,
                role="unknown",
                tenant_id=tenant.tenant_id,
                action="login",
                ok=False,
                ip=ip,
                note="invalid_credentials",
            )
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

        if not can_access_tenant(user, tenant.tenant_id):
            aud.record(
                actor=user.username,
                role=user.role,
                tenant_id=tenant.tenant_id,
                action="login",
                ok=False,
                ip=ip,
                note="tenant_forbidden",
            )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

        limiter.reset(ip)
        token = sess.issue(user.username)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=sess.ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path=SESSION_COOKIE_PATH,
        )
        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action="login",
            ok=True,
            ip=ip,
        )
        return {"ok": True, "user": user.to_public_dict(), "tenant": tenant.to_public_dict()}

    @app.post("/studio/{tenant_id}/api/auth/logout")
    def logout(tenant_id: str, request: Request, response: Response) -> dict[str, Any]:
        _require_csrf(request)
        user = _try_current_user(request)
        response.delete_cookie(key=SESSION_COOKIE_NAME, path=SESSION_COOKIE_PATH)
        aud.record(
            actor=user.username if user else "anonymous",
            role=user.role if user else "anonymous",
            tenant_id=tenant_id.strip().lower(),
            action="logout",
            ok=True,
            ip=_client_ip(request),
        )
        return {"ok": True}

    @app.get("/studio/{tenant_id}/api/me")
    def me(tenant_id: str, request: Request) -> dict[str, Any]:
        user, tenant = _require_tenant_access(request, tenant_id)
        return {"user": user.to_public_dict(), "tenant": tenant.to_public_dict()}

    # ---------------- Tenant Workspace APIs ----------------

    @app.get("/studio/{tenant_id}/api/kb/status")
    def kb_status(tenant_id: str, request: Request) -> dict[str, Any]:
        _, tenant = _require_tenant_access(request, tenant_id)
        return get_kb_status(tenant)

    @app.get("/studio/{tenant_id}/api/seeds")
    def list_seeds(
        tenant_id: str,
        request: Request,
        pillar: str = "",
        xhs_column: str = "",
        claim_status: str = "",
        q: str = "",
        include_strategy: bool = False,
    ) -> dict[str, Any]:
        user, tenant = _require_tenant_access(request, tenant_id)
        return load_seeds(
            tenant,
            pillar=pillar,
            xhs_column=xhs_column,
            claim_status=claim_status,
            q=q,
            include_strategy=include_strategy,
            claimed_by_user=user.username,
            claimed_by_display=user.display_name,
        )

    @app.post("/studio/{tenant_id}/api/seeds/{seed_id}/claim")
    def update_seed_claim(
        tenant_id: str,
        seed_id: str,
        body: ClaimRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        try:
            updated = claim_seed(
                tenant,
                seed_id,
                action=body.action,
                actor=user.username,
                display_name=user.display_name,
                note=body.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action=f"seed_{body.action}",
            target=seed_id,
            ok=True,
            ip=_client_ip(request),
            note=body.note[:120],
        )
        return {"ok": True, "seed": updated}

    @app.post("/studio/{tenant_id}/api/lint")
    def run_lint(tenant_id: str, body: LintRequest, request: Request) -> dict[str, Any]:
        _require_csrf(request)
        _, tenant = _require_tenant_access(request, tenant_id)
        linter = get_linter(tenant.linter_name)
        facts_path = tenant.kb_dir / "01_brand_facts_verified.md"
        facts_text = facts_path.read_text(encoding="utf-8", errors="replace") if facts_path.is_file() else ""
        report = linter(body.text, source_text=body.source_text, verified_kb_text=facts_text)
        return {"ok": True, "lint": report.to_dict()}

    @app.get("/studio/{tenant_id}/api/deep-sources")
    def list_deep_sources(
        tenant_id: str,
        request: Request,
        kind: str = "",
        q: str = "",
    ) -> dict[str, Any]:
        _, tenant = _require_tenant_access(request, tenant_id)
        return load_deep_sources(tenant, kind=kind, q=q)

    @app.post("/studio/{tenant_id}/api/deep-sources/{source_id}/mine")
    def mine_deep_source(
        tenant_id: str,
        source_id: str,
        body: DeepSourceMineRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        src = find_deep_source(tenant, source_id)
        if src is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该深水素材")
        episode_id = str(src.get("episode_id") or "").strip()
        if not src.get("has_full_transcript") or not episode_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="该素材暂无可深挖的播客全文缓存，请直接使用已拆解的切片。",
            )

        miner = transcript_miner
        if miner is None:
            try:
                from insightbot.adaptive_brief.deep_sources import mine_cached_transcript as _default_miner

                miner = _default_miner
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="播客全文深挖服务暂未就绪",
                ) from exc

        # Prefer sibling cache dir under the same state root if present, else let upstream default resolve
        candidate_cache = tenant.project_state_dir.parent.parent / "cache" / "podcast_transcripts"
        kwargs: dict[str, Any] = {}
        if candidate_cache.is_dir():
            kwargs["cache_dir"] = candidate_cache
        try:
            mined = miner(episode_id, body.query.strip(), **kwargs)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到对应的播客全文缓存") from exc
        except LLMError as exc:
            aud.record(
                actor=user.username,
                role=user.role,
                tenant_id=tenant.tenant_id,
                action="deep_source_mine",
                target=source_id,
                ok=False,
                ip=_client_ip(request),
                note=str(exc)[:180],
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"全文深挖模型调用失败：{exc}") from exc

        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action="deep_source_mine",
            target=source_id,
            ok=True,
            ip=_client_ip(request),
            note=body.query.strip()[:120],
        )
        telemetry.record_safe(
            tenant_id=tenant.tenant_id,
            actor=user.username,
            event="deep_source_mined",
            source_id=source_id,
            source_kind=str(src.get("kind") or "podcast"),
            source_name=str(mined.get("show_name") or src.get("show_name") or src.get("title") or ""),
            instruction=body.query.strip(),
        )
        return {
            "ok": True,
            "source_id": source_id,
            "episode_id": episode_id,
            "title": str(mined.get("title") or src.get("title") or ""),
            "show_name": str(mined.get("show_name") or src.get("show_name") or ""),
            "query": body.query.strip(),
            "extracted_markdown": str(mined.get("extracted_markdown") or ""),
            "quotes_count": int(mined.get("quotes_count") or 0),
        }

    @app.post("/studio/{tenant_id}/api/telemetry/event")
    def record_client_telemetry(
        tenant_id: str,
        body: TelemetryEventRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        ev = body.event.strip().lower()
        if ev not in CLIENT_ALLOWED_EVENTS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported telemetry event: {body.event}",
            )
        telemetry.record_safe(
            tenant_id=tenant.tenant_id,
            actor=user.username,
            event=ev,
            column=body.column,
            content_type=body.content_type,
            source_id=body.source_id,
            source_kind=body.source_kind,
            source_name=body.source_name,
            note_key=body.note_key,
            rule_ids=body.rule_ids,
            copy_target=body.copy_target,
        )
        return {"ok": True}

    @app.post("/studio/{tenant_id}/api/run/refine")
    def run_refine(
        tenant_id: str,
        body: RefineRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        try:
            res = engine.run_refine_draft(
                tenant,
                current_draft=body.current_draft,
                instruction=body.instruction,
                column=body.column,
                content_type=body.content_type,
                source_context=body.source_context,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        except LLMError as exc:
            aud.record(
                actor=user.username,
                role=user.role,
                tenant_id=tenant.tenant_id,
                action="workflow_refine",
                ok=False,
                ip=_client_ip(request),
                note=str(exc)[:180],
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"模型调用失败：{exc}") from exc

        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action="workflow_refine",
            target=res.final_verdict,
            ok=True,
            ip=_client_ip(request),
            note=f"elapsed={res.elapsed_s}s rewrite={res.rewrite_attempted}",
        )
        note_key = ""
        if isinstance(res.note, dict) and res.note.get("titles"):
            note_key = str(res.note["titles"][0])[:64]
        telemetry.record_safe(
            tenant_id=tenant.tenant_id,
            actor=user.username,
            event="draft_refined",
            column=body.column,
            content_type=body.content_type,
            note_key=note_key,
            instruction=body.instruction,
        )
        if res.lint and res.lint.verdict == "RED":
            red_ids = [f.rule_id for f in (res.lint.findings or []) if f.severity == "RED"]
            telemetry.record_safe(
                tenant_id=tenant.tenant_id,
                actor=user.username,
                event="seatbelt_triggered",
                column=body.column,
                content_type=body.content_type,
                note_key=note_key,
                rule_ids=red_ids,
            )
        return res.to_dict()

    @app.post("/studio/{tenant_id}/api/stream/{workflow}")
    def stream_workflow(
        tenant_id: str,
        workflow: str,
        body: WorkflowRunRequest,
        request: Request,
    ) -> StreamingResponse:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        wf = workflow.strip().lower()
        if wf not in ("angle", "draft", "refine", "qc", "interview"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown workflow: {workflow}")

        ip = _client_ip(request)
        events_q: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

        def emit_status(msg: str) -> None:
            events_q.put(("status", {"message": msg}))

        def emit_delta(chunk: str) -> None:
            events_q.put(("delta", {"text": chunk}))

        def worker() -> None:
            status_labels = {
                "angle": "正在为你拆解切口…",
                "draft": "正在为你撰写纯文字笔记…",
                "refine": "正在按你的指令局部微调…",
                "qc": "正在逐句体检并准备干净终稿…",
                "interview": "正在为你准备约采问题与微信模板…",
            }
            emit_status(status_labels.get(wf, "正在生成…"))
            try:
                if wf == "angle":
                    res = engine.run_angle(
                        tenant,
                        source_text=body.source_text,
                        target_pillar=body.target_pillar,
                        target_column=body.target_column,
                        on_delta=emit_delta,
                    )
                elif wf == "draft":
                    res = engine.run_draft(
                        tenant,
                        brief_text=body.brief_text,
                        column=body.column,
                        content_type=body.content_type,
                        pages=body.pages,
                        pillar=body.pillar,
                        on_delta=emit_delta,
                        on_status=emit_status,
                    )
                elif wf == "refine":
                    res = engine.run_refine_draft(
                        tenant,
                        current_draft=body.current_draft,
                        instruction=body.instruction,
                        column=body.column,
                        content_type=body.content_type,
                        source_context=body.source_context,
                        on_delta=emit_delta,
                        on_status=emit_status,
                    )
                elif wf == "qc":
                    res = engine.run_qc(
                        tenant,
                        draft_text=body.draft_text,
                        review_gate=body.review_gate,
                        content_type=body.content_type,
                        source_context=body.source_context,
                        on_delta=emit_delta,
                    )
                else:
                    res = engine.run_interview(
                        tenant,
                        interviewee_role=body.interviewee_role,
                        topic=body.topic,
                        target_column=body.target_column,
                        on_delta=emit_delta,
                    )
                aud.record(
                    actor=user.username,
                    role=user.role,
                    tenant_id=tenant.tenant_id,
                    action=f"workflow_{wf}",
                    target=res.final_verdict,
                    ok=True,
                    ip=ip,
                    note=f"stream=1 elapsed={res.elapsed_s}s rewrite={res.rewrite_attempted}",
                )
                note_key = ""
                if isinstance(res.note, dict) and res.note.get("titles"):
                    note_key = str(res.note["titles"][0])[:64]
                if wf == "refine":
                    telemetry.record_safe(
                        tenant_id=tenant.tenant_id,
                        actor=user.username,
                        event="draft_refined",
                        column=body.column,
                        content_type=body.content_type,
                        note_key=note_key,
                        instruction=body.instruction,
                    )
                if wf in ("draft", "refine") and res.lint and res.lint.verdict == "RED":
                    red_ids = [f.rule_id for f in (res.lint.findings or []) if f.severity == "RED"]
                    telemetry.record_safe(
                        tenant_id=tenant.tenant_id,
                        actor=user.username,
                        event="seatbelt_triggered",
                        column=body.column,
                        content_type=body.content_type,
                        note_key=note_key,
                        rule_ids=red_ids,
                    )
                events_q.put(("done", res.to_dict()))
            except ValueError as exc:
                events_q.put(("error", {"detail": str(exc)}))
            except LLMError as exc:
                aud.record(
                    actor=user.username,
                    role=user.role,
                    tenant_id=tenant.tenant_id,
                    action=f"workflow_{wf}",
                    ok=False,
                    ip=ip,
                    note=f"stream=1 err={str(exc)[:160]}",
                )
                events_q.put(("error", {"detail": f"模型调用失败：{exc}"}))
            except Exception as exc:
                events_q.put(("error", {"detail": f"生成异常：{exc}"}))
            finally:
                events_q.put(None)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        def event_gen() -> Iterator[str]:
            while True:
                item = events_q.get()
                if item is None:
                    break
                ev, data = item
                yield _sse_frame(ev, data)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/studio/{tenant_id}/api/run/{workflow}")
    def run_workflow(
        tenant_id: str,
        workflow: str,
        body: WorkflowRunRequest,
        request: Request,
    ) -> dict[str, Any]:
        _require_csrf(request)
        user, tenant = _require_tenant_access(request, tenant_id)
        wf = workflow.strip().lower()
        if wf not in ("angle", "draft", "qc", "interview"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown workflow: {workflow}")

        try:
            if wf == "angle":
                res = engine.run_angle(
                    tenant,
                    source_text=body.source_text,
                    target_pillar=body.target_pillar,
                    target_column=body.target_column,
                )
            elif wf == "draft":
                res = engine.run_draft(
                    tenant,
                    brief_text=body.brief_text,
                    column=body.column,
                    content_type=body.content_type,
                    pages=body.pages,
                    pillar=body.pillar,
                )
            elif wf == "qc":
                res = engine.run_qc(
                    tenant,
                    draft_text=body.draft_text,
                    review_gate=body.review_gate,
                    content_type=body.content_type,
                    source_context=body.source_context,
                )
            else:
                res = engine.run_interview(
                    tenant,
                    interviewee_role=body.interviewee_role,
                    topic=body.topic,
                    target_column=body.target_column,
                )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        except LLMError as exc:
            aud.record(
                actor=user.username,
                role=user.role,
                tenant_id=tenant.tenant_id,
                action=f"workflow_{wf}",
                ok=False,
                ip=_client_ip(request),
                note=str(exc)[:180],
            )
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"模型调用失败：{exc}") from exc

        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action=f"workflow_{wf}",
            target=res.final_verdict,
            ok=True,
            ip=_client_ip(request),
            note=f"elapsed={res.elapsed_s}s rewrite={res.rewrite_attempted}",
        )
        return res.to_dict()

    @app.get("/studio/{tenant_id}/api/export-external-pack")
    def export_external_pack(tenant_id: str, request: Request) -> Response:
        user, tenant = _require_tenant_access(request, tenant_id)
        try:
            zip_bytes, filename = build_external_brief_zip(tenant)
        except ValueError as exc:
            aud.record(
                actor=user.username,
                role=user.role,
                tenant_id=tenant.tenant_id,
                action="export_external_pack",
                ok=False,
                ip=_client_ip(request),
                note=str(exc)[:180],
            )
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc

        aud.record(
            actor=user.username,
            role=user.role,
            tenant_id=tenant.tenant_id,
            action="export_external_pack",
            target=filename,
            ok=True,
            ip=_client_ip(request),
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename=\"{quote(filename)}\"",
                "Cache-Control": "no-store",
            },
        )

    return app


app = create_app()
