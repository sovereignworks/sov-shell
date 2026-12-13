"""FastAPI routes for FilmStudio SOV-APP v0, Pull-Only Worker API & Shared Agent Inbox."""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from sov_shell.coach import run_coach_pro_turn
from sov_shell.filmstudio import (
    FilmStudioStore,
    IdempotencyConflictError,
    build_director_prompt,
    parse_film_proposals,
)
from sov_shell.host import MegaAppHost

_SAFE_PREVIEW_RE = re.compile(r"^fjob_[a-zA-Z0-9]{6,24}\.(png|jpg|jpeg|webp|mp4|webm)$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateProjectBody(_Strict):
    title: str
    world_id: str = ""
    logline: str = ""
    director_model: str = "gpt-6.3-astra"


class CreateShotBody(_Strict):
    title: str
    duration_s: float = 8.0
    camera_move: str = "flyover"
    location: str = ""
    asset_ref: str = ""
    notes: str = ""


class PatchShotBody(_Strict):
    title: str | None = None
    duration_s: float | None = None
    camera_move: str | None = None
    location: str | None = None
    asset_ref: str | None = None
    notes: str | None = None
    status: str | None = None


class EnqueueJobBody(_Strict):
    kind: str
    shot_id: str = ""
    idempotency_key: str = ""
    payload: dict[str, Any] = {}


class DirectorBody(_Strict):
    message: str


class ApplyProposalBody(_Strict):
    proposal: dict[str, Any]


class WorkerClaimBody(_Strict):
    worker_id: str
    kinds: list[str] = []


class WorkerCompleteBody(_Strict):
    worker_id: str
    ok: bool
    result: dict[str, Any] = {}
    error_text: str = ""
    preview_b64: str = ""
    preview_ext: str = ""


class PostHandoffBody(_Strict):
    recipient: str
    topic: str
    body: str
    ref_id: str = ""
    needs_human_approval: bool = False


class ReplyHandoffBody(_Strict):
    reply_text: str
    status: str = "replied"


def _resolve_worker_token(data_dir: Path) -> str:
    env_file = (os.environ.get("SOV_FILM_WORKER_TOKEN_FILE") or "").strip()
    if env_file:
        path = Path(env_file)
        if not path.is_file():
            raise PermissionError("SOV_FILM_WORKER_TOKEN_FILE is configured but missing")
        tok = path.read_text(encoding="utf-8").strip()
        if not tok:
            raise PermissionError("SOV_FILM_WORKER_TOKEN_FILE is empty")
        return tok
    auto = data_dir / "film_worker_token"
    if auto.is_file():
        tok = auto.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    tok = secrets.token_urlsafe(32)
    auto.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(auto), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (tok + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return tok


def _check_worker_bearer(expected: str, authorization: str | None) -> None:
    raw = (authorization or "").strip()
    if not raw.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing worker Bearer token")
    supplied = raw[7:].strip()
    if not supplied or not secrets.compare_digest(expected, supplied):
        raise HTTPException(status_code=401, detail="Invalid worker Bearer token")


def _validated_agile_url(raw_url: str) -> str:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return raw_url.strip().rstrip("/")
    if parsed.scheme == "https" and host.endswith(".ts.net"):
        return raw_url.strip().rstrip("/")
    raise PermissionError("SOV_AGILE_URL must target loopback http or tailnet https")


def _agile_action(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    token_file = (os.environ.get("SOV_AGILE_TOKEN_FILE") or "").strip()
    if not token_file:
        return {"ok": True, "configured": False, "result": []}
    path = Path(token_file)
    if not path.is_file() or not (token := path.read_text(encoding="utf-8").strip()):
        return {"ok": True, "configured": False, "result": []}
    base = _validated_agile_url(os.environ.get("SOV_AGILE_URL") or "http://127.0.0.1:18780")
    req = urllib.request.Request(
        f"{base}/v1/rpc",
        data=json.dumps({"schema_version": 1, "op": operation, "args": params}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - validated loopback/ts.net URL
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise HTTPException(status_code=exc.code, detail=f"Agile inbox error: {detail}") from None
    except urllib.error.URLError as exc:
        raise HTTPException(
            status_code=503, detail=f"Agile inbox unavailable: {exc.reason}"
        ) from None
    body["configured"] = True
    return body


def _run_film_or_http(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _run_director_turn(
    host: MegaAppHost, store: FilmStudioStore, project_id: str, message: str
) -> dict[str, Any]:
    bundle = store.get_project_bundle(project_id)
    prompt = build_director_prompt(bundle, message)
    proj = bundle["project"]
    agent_url, token_file, _ = host.coach_cfg
    model = str(proj.get("director_model") or "gpt-6.3-astra")
    if agent_url and token_file and Path(token_file).is_file():
        sess = host.state.create_session(
            "filmstudio",
            active_lane="story-coach-pro",
            pack_sha256="filmstudio-v0",
            scope=f"film:{project_id}",
        )
        raw = run_coach_pro_turn(
            state=host.state,
            session_id=str(sess["session_id"]),
            lane="story-coach-pro",
            message=prompt,
            agent_url=agent_url,
            token_file=token_file,
            model_hint=json.dumps({"client": "codex", "model": model}),
        )
        reply_text = str(raw.get("reply") or "")
        used_model = str(raw.get("model") or model)
    else:
        reply_text = (
            f"Director ready for **{proj['title']}** (offline preview mode). "
            "Approve the proposed shot or self-test job below to verify your Bombadil worker pipeline.\n\n"
            "```film-proposals\n"
            + json.dumps(
                [
                    {
                        "kind": "add_shot",
                        "title": message.strip()[:64] or "Establishing Flyover",
                        "duration_s": 8.0,
                        "camera_move": "flyover",
                        "location": proj["title"],
                        "notes": "Drafted from Creative Director prompt.",
                    },
                    {
                        "kind": "queue_job",
                        "job_kind": "check_glb_selftest",
                        "shot_id": "",
                        "payload": {"instances": 3},
                    },
                ]
            )
            + "\n```"
        )
        used_model = "local-offline-director"
    display, proposals = parse_film_proposals(reply_text)
    return {"ok": True, "model": used_model, "reply": display, "proposals": proposals}


def _apply_shot_proposal(
    store: FilmStudioStore, project_id: str, prop: dict[str, Any]
) -> dict[str, Any]:
    shot = store.add_shot(
        project_id,
        title=str(prop.get("title") or "Untitled Shot"),
        duration_s=float(prop.get("duration_s") or 8.0),
        camera_move=str(prop.get("camera_move") or "flyover"),
        location=str(prop.get("location") or ""),
        asset_ref=str(prop.get("asset_ref") or ""),
        notes=str(prop.get("notes") or ""),
    )
    return {"ok": True, "applied": "add_shot", "shot": shot}


def _apply_job_proposal(
    store: FilmStudioStore, project_id: str, prop: dict[str, Any]
) -> dict[str, Any]:
    raw_payload = prop.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    job = store.enqueue_job(
        project_id,
        kind=str(prop.get("job_kind") or "check_glb_selftest"),
        shot_id=str(prop.get("shot_id") or ""),
        payload=payload,
    )
    return {"ok": True, "applied": "queue_job", "job": job}


def _apply_handoff_proposal(project_id: str, prop: dict[str, Any]) -> dict[str, Any]:
    res = _agile_action(
        "post_handoff",
        {
            "recipient": str(prop.get("recipient") or "neon"),
            "topic": str(prop.get("topic") or "FilmStudio Director Brief"),
            "body": str(prop.get("body") or ""),
            "ref_id": str(prop.get("ref_id") or project_id),
            "needs_human_approval": bool(prop.get("needs_human_approval", False)),
        },
    )
    if not res.get("configured"):
        raise HTTPException(status_code=503, detail="Shared Agent Inbox token is not configured")
    return {"ok": True, "applied": "post_handoff", "handoff": res.get("result")}


def _apply_proposal(
    store: FilmStudioStore, project_id: str, prop: dict[str, Any]
) -> dict[str, Any]:
    kind = str(prop.get("kind") or "")
    if kind == "add_shot":
        return _apply_shot_proposal(store, project_id, prop)
    if kind == "queue_job":
        return _apply_job_proposal(store, project_id, prop)
    if kind == "post_handoff":
        return _apply_handoff_proposal(project_id, prop)
    raise ValueError(f"Unsupported proposal kind: {kind}")


def _register_inbox_routes(
    app: FastAPI,
    check_session: Callable[[str | None], None],
    check_mutation: Callable[[str | None, str | None], None],
) -> None:
    @app.get("/api/inbox/handoffs")
    def inbox_list(
        status: str = "",
        ref_id: str = "",
        sov_shell_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        params: dict[str, Any] = {"limit": 50}
        if status.strip():
            params["status"] = status.strip()
        if ref_id.strip():
            params["ref_id"] = ref_id.strip()
        res = _agile_action("list_handoffs", params)
        return {
            "ok": True,
            "configured": bool(res.get("configured")),
            "handoffs": res.get("result") or [],
        }

    @app.post("/api/inbox/handoffs")
    def inbox_post(
        body: PostHandoffBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        res = _agile_action("post_handoff", body.model_dump())
        if not res.get("configured"):
            raise HTTPException(
                status_code=503, detail="Shared Agent Inbox token is not configured"
            )
        return {"ok": True, "handoff": res.get("result")}

    @app.post("/api/inbox/handoffs/{handoff_id}/reply")
    def inbox_reply(
        handoff_id: str,
        body: ReplyHandoffBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        res = _agile_action(
            "reply_handoff",
            {"handoff_id": handoff_id, "reply_text": body.reply_text, "status": body.status},
        )
        if not res.get("configured"):
            raise HTTPException(
                status_code=503, detail="Shared Agent Inbox token is not configured"
            )
        return {"ok": True, "handoff": res.get("result")}


def register_filmstudio_routes(
    app: FastAPI,
    host: MegaAppHost,
    *,
    check_session: Callable[[str | None], None],
    check_mutation: Callable[[str | None, str | None], None],
) -> None:
    """Attach FilmStudio SOV-APP v0, Pull-Only Worker, and Shared Agent Inbox routes."""
    store = FilmStudioStore(host.vault, host.data_dir / "film_previews")
    worker_token = _resolve_worker_token(host.data_dir)
    app.state.film_store = store
    app.state.film_worker_token = worker_token

    @app.get("/api/film/projects")
    def list_projects(sov_shell_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {"ok": True, "projects": store.list_projects(), "worlds": host.vault.list_worlds()}

    @app.post("/api/film/projects")
    def create_project(
        body: CreateProjectBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "project": _run_film_or_http(lambda: store.create_project(**body.model_dump())),
        }

    @app.get("/api/film/projects/{project_id}")
    def get_project(
        project_id: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {
            "ok": True,
            "bundle": _run_film_or_http(lambda: store.get_project_bundle(project_id)),
        }

    @app.post("/api/film/projects/{project_id}/shots")
    def create_shot(
        project_id: str,
        body: CreateShotBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        shot = _run_film_or_http(lambda: store.add_shot(project_id, **body.model_dump()))
        return {"ok": True, "shot": shot, "bundle": store.get_project_bundle(project_id)}

    @app.patch("/api/film/shots/{shot_id}")
    def patch_shot(
        shot_id: str,
        body: PatchShotBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        shot = _run_film_or_http(
            lambda: store.update_shot(shot_id, body.model_dump(exclude_none=True))
        )
        return {"ok": True, "shot": shot}

    @app.post("/api/film/projects/{project_id}/jobs")
    def create_job(
        project_id: str,
        body: EnqueueJobBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        job = _run_film_or_http(lambda: store.enqueue_job(project_id, **body.model_dump()))
        return {"ok": True, "job": job, "bundle": store.get_project_bundle(project_id)}

    @app.post("/api/film/projects/{project_id}/director")
    def run_director(
        project_id: str,
        body: DirectorBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return _run_film_or_http(lambda: _run_director_turn(host, store, project_id, body.message))

    @app.post("/api/film/projects/{project_id}/proposals/apply")
    def apply_proposal(
        project_id: str,
        body: ApplyProposalBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        out = _run_film_or_http(lambda: _apply_proposal(store, project_id, body.proposal))
        out["bundle"] = store.get_project_bundle(project_id)
        return out

    @app.get("/api/film/previews/{filename}")
    def get_preview(
        filename: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> FileResponse:
        check_session(sov_shell_session)
        if not _SAFE_PREVIEW_RE.fullmatch(filename):
            raise HTTPException(status_code=400, detail="Invalid preview filename")
        target = (store.previews_dir / filename).resolve()
        if not target.is_relative_to(store.previews_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="Preview not found")
        return FileResponse(
            target, headers={"Content-Disposition": f'inline; filename="{target.name}"'}
        )

    @app.post("/api/film/worker/claim")
    def worker_claim(
        body: WorkerClaimBody, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        _check_worker_bearer(worker_token, authorization)
        job = _run_film_or_http(lambda: store.claim_next_job(body.worker_id, body.kinds or None))
        return {"ok": True, "job": job}

    @app.post("/api/film/worker/jobs/{job_id}/complete")
    def worker_complete(
        job_id: str,
        body: WorkerCompleteBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_worker_bearer(worker_token, authorization)
        job = _run_film_or_http(lambda: store.complete_job(job_id, **body.model_dump()))
        return {"ok": True, "job": job}

    _register_inbox_routes(app, check_session, check_mutation)
