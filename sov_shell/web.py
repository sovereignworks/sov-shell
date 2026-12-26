"""Thin mobile-first FastAPI web host for SOV Mega-App Shell.

Bind to 127.0.0.1 (single worker) or behind an authenticated Tailscale reverse proxy.
Enforces TrustedHostMiddleware, HttpOnly SameSite=Strict session cookie on all /api/* routes,
double-submit X-Sov-Shell-Token CSRF check on mutations, server-side approver identity,
opaque-origin CSP sandboxing on /api/ui/* widgets, and clickjacking/nosniff headers.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, Header, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, ConfigDict
from sov_expert.config import SubscriptionDisabledError

from sov_shell.agent_native import ShellEventBus, register_agent_native_routes
from sov_shell.filmstudio_routes import register_filmstudio_routes
from sov_shell.host import MegaAppHost
from sov_shell.vault_routes import register_vault_routes
from sov_shell.writer_tools import register_writer_tools_routes

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
_SAFE_FILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")
_ALLOWED_EXTS = frozenset({".jpg", ".jpeg", ".png", ".pdf", ".zip", ".typ", ".epub"})
_WIDGET_CSP = (
    "sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; frame-ancestors 'self'"
)
_APP_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; frame-src 'self'; frame-ancestors 'none'"
)


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolCallBody(_StrictBody):
    tool: str
    arguments: dict[str, Any] = {}
    scope: str = ""
    lane: str = "qwen-aule-local"


class PromptBody(_StrictBody):
    message: str
    scope: str = ""
    lane: str = "qwen-aule-local"


class ApprovalBody(_StrictBody):
    """Server assigns resolved_by from authenticated identity (never client-supplied)."""

    decision: str
    note: str = ""


class BridgeSessionBody(_StrictBody):
    widget_uri: str
    frame_id: str
    bound_scope: str = ""


class BridgeRevokeBody(_StrictBody):
    bridge_token: str
    frame_id: str = ""


class BridgeCallBody(_StrictBody):
    bridge_token: str
    frame_id: str
    widget_uri: str
    tool: str
    arguments: dict[str, Any] = {}
    scope: str = ""


def _safe_file(base_dir: Path, entity_id: str, filename: str) -> Path:
    if (
        not _SAFE_ID_RE.fullmatch(entity_id)
        or not _SAFE_FILE_RE.fullmatch(filename)
        or ".." in filename
        or Path(filename).suffix.lower() not in _ALLOWED_EXTS
    ):
        raise HTTPException(status_code=400, detail="Invalid or disallowed path component")
    root = base_dir.resolve()
    sub = (root / entity_id).resolve()
    if not sub.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Invalid path")
    cand = sub / filename
    target = cand.resolve()
    if cand.is_symlink() or not target.is_relative_to(sub) or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return target


def _check_session(expected_cookie: str, supplied_cookie: str | None) -> None:
    if not supplied_cookie or not secrets.compare_digest(expected_cookie, supplied_cookie):
        raise HTTPException(status_code=401, detail="Missing or invalid shell session")


def _check_mutation_auth(
    expected_cookie: str,
    expected_csrf: str,
    supplied_cookie: str | None,
    supplied_csrf: str | None,
) -> None:
    _check_session(expected_cookie, supplied_cookie)
    if not supplied_csrf or not secrets.compare_digest(expected_csrf, supplied_csrf):
        raise HTTPException(status_code=403, detail="Missing or invalid X-Sov-Shell-Token")


def _run_or_http(fn: Any) -> Any:
    try:
        return fn()
    except (PermissionError, SubscriptionDisabledError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _register_bridge_routes(
    app: FastAPI, host: MegaAppHost, session_secret: str, csrf_token: str
) -> None:
    @app.post("/api/bridge/session")
    def bridge_session(
        body: BridgeSessionBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        return _run_or_http(
            lambda: host.issue_bridge_session(
                body.widget_uri, body.frame_id, bound_scope=body.bound_scope
            )
        )

    @app.post("/api/bridge/revoke")
    def bridge_revoke(
        body: BridgeRevokeBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        return _run_or_http(
            lambda: host.revoke_bridge_session(
                bridge_token=body.bridge_token, frame_id=body.frame_id
            )
        )

    @app.post("/api/bridge/call")
    def bridge_call(
        body: BridgeCallBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        return {
            "gateway": _run_or_http(
                lambda: host.call_bridge_tool(
                    bridge_token=body.bridge_token,
                    frame_id=body.frame_id,
                    widget_uri=body.widget_uri,
                    tool_name=body.tool,
                    args=body.arguments,
                    scope=body.scope,
                )
            ),
            "status": host.status_snapshot(),
        }


def _register_routes(app: FastAPI, host: MegaAppHost, session_secret: str, csrf_token: str) -> None:
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "app": "sov-shell",
            "composed_expert_id": host.pack.expert_id,
            "pack_sha256": host.pack.pack_sha256[:16],
        }

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
        resp = HTMLResponse(html.replace("__SOV_SHELL_TOKEN__", csrf_token))
        resp.set_cookie(
            key="sov_shell_session",
            value=session_secret,
            httponly=True,
            samesite="strict",
        )
        return resp

    @app.get("/api/status")
    def status(sov_shell_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        _check_session(session_secret, sov_shell_session)
        return host.status_snapshot()

    @app.get("/api/approvals")
    def approvals(
        status_filter: str = "pending",
        sov_shell_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _check_session(session_secret, sov_shell_session)
        return {"tickets": host.list_confirmations(status=status_filter or None)}

    @app.post("/api/tool")
    def call_tool(
        body: ToolCallBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        return {
            "gateway": _run_or_http(
                lambda: host.call_tool(body.tool, body.arguments, scope=body.scope, lane=body.lane)
            ),
            "status": host.status_snapshot(),
        }

    @app.post("/api/prompt")
    def prompt(
        body: PromptBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        return {
            "turn": _run_or_http(
                lambda: host.handle_prompt(body.message, scope=body.scope, lane=body.lane)
            ),
            "status": host.status_snapshot(),
        }

    @app.post("/api/approvals/{ticket_id}")
    def decide_approval(
        ticket_id: str,
        body: ApprovalBody,
        request: Request,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_mutation_auth(session_secret, csrf_token, sov_shell_session, x_sov_shell_token)
        trusted_hdr = os.environ.get("SOV_SHELL_TRUSTED_IDENTITY_HEADER", "").strip()
        peer_ip = request.client.host if request.client else ""
        approver = (
            (request.headers.get(trusted_hdr) or "").strip() or "local-owner"
            if trusted_hdr and peer_ip in ("127.0.0.1", "::1")
            else "local-owner"
        )
        return {
            "decision": _run_or_http(
                lambda: host.decide_confirmation(
                    ticket_id, decision=body.decision, resolved_by=approver, note=body.note
                )
            ),
            "status": host.status_snapshot(),
        }

    @app.get("/api/ui/{expert_id}/{widget_name}", response_class=HTMLResponse)
    def ui_widget(
        expert_id: str,
        widget_name: str,
        sov_shell_session: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        _check_session(session_secret, sov_shell_session)
        if not _SAFE_ID_RE.fullmatch(expert_id) or not _SAFE_ID_RE.fullmatch(widget_name):
            raise HTTPException(status_code=400, detail="Invalid widget URI")
        return HTMLResponse(
            _run_or_http(lambda: host.read_ui_resource(f"ui://{expert_id}/{widget_name}")),
            headers={"Content-Security-Policy": _WIDGET_CSP},
        )

    @app.get("/api/cover-files/{project_id}/{filename}")
    def cover_file(
        project_id: str,
        filename: str,
        sov_shell_session: str | None = Cookie(default=None),
    ) -> FileResponse:
        _check_session(session_secret, sov_shell_session)
        target = _safe_file(host.cover_store.exports_dir, project_id, filename)
        disp = "inline" if target.suffix.lower() in (".jpg", ".jpeg", ".png") else "attachment"
        return FileResponse(
            target, headers={"Content-Disposition": f'{disp}; filename="{target.name}"'}
        )

    @app.get("/api/release-files/{release_id}/{filename}")
    def release_file(
        release_id: str,
        filename: str,
        sov_shell_session: str | None = Cookie(default=None),
    ) -> FileResponse:
        _check_session(session_secret, sov_shell_session)
        target = _safe_file(host.pub_store.data_dir / "releases", release_id, filename)
        return FileResponse(
            target, headers={"Content-Disposition": f'attachment; filename="{target.name}"'}
        )


def _resolve_allowed_hosts(explicit: list[str] | None) -> list[str]:
    if explicit is not None:
        return [h.strip().lower() for h in explicit]
    base = ["127.0.0.1", "localhost", "sov-factory", "sov-apps"]
    raw = os.environ.get("SOV_SHELL_ALLOWED_HOSTS", "")
    for item in raw.split(","):
        host = item.strip().lower()
        if not host:
            continue
        if "*" in host or ":" in host:
            raise ValueError("Wildcards and ports are forbidden in SOV_SHELL_ALLOWED_HOSTS")
        if host not in base:
            base.append(host)
    return base


def create_app(
    data_dir: str | Path | None = None, *, allowed_hosts: list[str] | None = None
) -> FastAPI:
    ddir = Path(data_dir or os.environ.get("SOV_SHELL_DATA_DIR") or "./shell_data").resolve()
    host = MegaAppHost(ddir)
    session_secret = secrets.token_urlsafe(24)
    csrf_token = secrets.token_urlsafe(24)
    hosts = _resolve_allowed_hosts(allowed_hosts)

    app = FastAPI(title="SovereignWorks", version="0.1.0")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        resp: Response = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        if not request.url.path.startswith("/api/ui/"):
            resp.headers["X-Frame-Options"] = "DENY"
            resp.headers["Content-Security-Policy"] = _APP_CSP
        return resp

    app.state.host = host
    app.state.event_bus = ShellEventBus()
    app.state.csrf_token = csrf_token
    app.state.session_secret = session_secret
    _register_routes(app, host, session_secret, csrf_token)
    _register_bridge_routes(app, host, session_secret, csrf_token)
    register_vault_routes(
        app,
        host,
        check_session=lambda c: _check_session(session_secret, c),
        check_mutation=lambda c, t: _check_mutation_auth(session_secret, csrf_token, c, t),
        run_or_http=_run_or_http,
    )
    register_writer_tools_routes(
        app,
        host,
        check_session=lambda c: _check_session(session_secret, c),
        check_mutation=lambda c, t: _check_mutation_auth(session_secret, csrf_token, c, t),
        run_or_http=_run_or_http,
    )
    register_agent_native_routes(
        app,
        host,
        app.state.event_bus,
        check_session=lambda c: _check_session(session_secret, c),
        check_mutation=lambda c, t: _check_mutation_auth(session_secret, csrf_token, c, t),
        run_or_http=_run_or_http,
    )
    register_filmstudio_routes(
        app,
        host,
        check_session=lambda c: _check_session(session_secret, c),
        check_mutation=lambda c, t: _check_mutation_auth(session_secret, csrf_token, c, t),
    )
    return app
