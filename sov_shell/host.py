"""Composed Mega-App host mounting CODEX + Cover Studio + Publishing under one sov-expert PolicyGateway.

Designed for single-worker local / Tailscale personal deployment.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from codex_app import db as codex_db
from codex_app.domain.tiptap import read_document
from codex_app.schemas import StoryCreate
from codex_app.services import stories as codex_stories
from codex_app.services.auth import hash_password
from codex_app.services.mcp_handlers import (
    build_changeset_verifier as build_codex_verifier,
)
from codex_app.services.mcp_handlers import build_codex_tool_handlers
from codex_app.services.scene_prose import save_prose
from sov_cover.mcp_server import build_tool_handlers as build_cover_handlers
from sov_cover.store import CoverStore
from sov_expert.acp import LocalAcpAgent
from sov_expert.compose import compose_packs
from sov_expert.config import LocalBrokerConfig
from sov_expert.gateway import PolicyGateway, canonical_args
from sov_expert.state import StateStore
from sov_pub_kit.sov_bridge import PublishDeskStore, build_publish_tool_handlers

from sov_shell.plugins import ScopeRegistry, load_pack_metadata

ALLOWED_LANES = frozenset({"qwen-aule-local", "claude-opus-5-5", "codex-5-4", "agy"})
_MAX_CACHED_SESSIONS = 64

_DEFAULT_PACK_ROOTS = (
    Path("/home/neon/work/the-infinite-codex/packs/codex-sage"),
    Path("/home/neon/work/sov-cover/packs/cover-studio"),
    Path("/home/neon/work/sov-pub-kit/packs/publish-desk"),
)


def _resolve_pack_dirs(pack_dirs: Sequence[str | Path] | None = None) -> list[Path]:
    if pack_dirs:
        return [Path(p).resolve() for p in pack_dirs]
    env_roots = [
        p.strip() for p in os.environ.get("SOV_SHELL_PACK_DIRS", "").split(os.pathsep) if p.strip()
    ]
    base = (
        [Path(p).resolve() for p in env_roots]
        if env_roots
        else [p.resolve() for p in _DEFAULT_PACK_ROOTS]
    )
    extra = [
        Path(p.strip()).resolve()
        for p in os.environ.get("SOV_SHELL_EXTRA_PACKS", "").split(os.pathsep)
        if p.strip()
    ]
    return base + extra


class _ScopedGatewayProxy:
    """Enforces ScopeRegistry under host lock with audited structured denials for LocalAcpAgent & MCP."""

    def __init__(
        self,
        gateway: PolicyGateway,
        state: StateStore,
        scopes: ScopeRegistry,
        lock: threading.RLock,
    ) -> None:
        self._gateway = gateway
        self._state = state
        self._scopes = scopes
        self._lock = lock

    def audit_scope_denial(
        self, session_id: str, lane: str, tool_name: str, args: dict[str, Any], scope: str, msg: str
    ) -> None:
        _, digest = canonical_args(args)
        self._state.record_audit(
            expert_id=self._gateway.pack.expert_id,
            scope=scope,
            session_id=session_id,
            lane=lane,
            tool_name=tool_name,
            data_class="scope_guard",
            decision="DENIED_SCOPE",
            args_sha256=digest,
            detail=msg[:240],
        )

    def call_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        session_id: str,
        lane: str,
        confirmation_ticket_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sess = self._state.get_session(session_id)
            scope = str(sess.get("scope") or "")
            try:
                self._scopes.validate_call(tool_name, args, scope)
            except ValueError as exc:
                self.audit_scope_denial(session_id, lane, tool_name, args, scope, str(exc))
                return {"ok": False, "status": "DENIED_SCOPE", "error": str(exc)}
            return self._gateway.call_tool(
                tool_name,
                args,
                session_id=session_id,
                lane=lane,
                confirmation_ticket_id=confirmation_ticket_id,
            )

    def handle_mcp_request(self, raw: str, *, session_id: str, lane: str) -> str | None:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return json.dumps(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            )
        if not isinstance(parsed, dict):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "JSON-RPC payload must be an object"},
                }
            )
        with self._lock:
            if parsed.get("method") == "tools/call":
                raw_params = parsed.get("params")
                params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
                tname = str(params.get("name") or "")
                raw_args = params.get("arguments")
                args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
                scope = ""
                try:
                    sess = self._state.get_session(session_id)
                    scope = str(sess.get("scope") or "")
                    self._scopes.validate_call(tname, args, scope)
                except (KeyError, ValueError) as exc:
                    if isinstance(exc, ValueError):
                        self.audit_scope_denial(session_id, lane, tname, args, scope, str(exc))
                    return json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": parsed.get("id"),
                            "error": {"code": -32602, "message": str(exc)},
                        }
                    )
                parsed["params"] = {"name": tname, "arguments": args}
            return self._gateway.handle_mcp_request(
                json.dumps(parsed), session_id=session_id, lane=lane
            )

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._gateway.list_tools()

    def list_resources(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._gateway.list_resources()

    def close(self) -> None:
        with self._lock:
            self._gateway.close()


def _seed_demo_novel(sf: Any) -> tuple[int, int]:
    """Seed one demo novel on first boot for local dogfooding."""
    with sf() as s:
        existing_u = s.query(codex_db.User).filter_by(username="ken").first()
        if existing_u is not None:
            st = s.query(codex_db.Story).filter_by(owner_id=existing_u.id, archived=False).first()
            if st is not None:
                return int(existing_u.id), int(st.id)
        u = existing_u or codex_db.User(
            username="ken",
            display_name="Ken Mercer",
            password_hash=hash_password("demo-local-only"),
        )
        if existing_u is None:
            s.add(u)
            s.commit()
            s.refresh(u)
        story = codex_stories.create_story(
            s,
            u.id,
            StoryCreate(
                title="The Lantern at Saltmarsh", genre="Gothic Mystery", template="three_act"
            ),
        )
        act = (
            s.query(codex_db.Act)
            .filter_by(story_id=story.id)
            .order_by(codex_db.Act.position)
            .first()
        )
        assert act is not None
        for idx in range(1, 11):
            sc = codex_db.Scene(
                story_id=story.id,
                act_id=act.id,
                title=f"Chapter {idx}: Tide Mark {idx}",
                position=idx,
            )
            s.add(sc)
            s.commit()
            s.refresh(sc)
            prose = (
                f"At dusk in Saltmarsh, chapter {idx} unfolded beneath the swinging green lantern over the granite seawall. "
                * 100
            )
            doc = read_document(
                {
                    "type": "doc",
                    "content": [
                        {"type": "paragraph", "content": [{"type": "text", "text": prose}]}
                    ],
                }
            )
            seq = read_document(
                {
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": f"Clara noted tide mark {idx}."}],
                        }
                    ],
                }
            )
            save_prose(s, sc.id, 1, doc, seq)
        return int(u.id), int(story.id)


class MegaAppHost:
    """Single PolicyGateway runtime composing CODEX + Cover Studio + Publishing (+ plug-in packs)."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        pack_dirs: Sequence[str | Path] | None = None,
        seed_demo: bool = True,
        qwen_base_url: str | None = None,
        qwen_model: str = "qwen4",
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.pack_dirs = _resolve_pack_dirs(pack_dirs)
        self.pack = compose_packs(self.pack_dirs)
        self.pack_manifests, self.scopes = load_pack_metadata(self.pack_dirs)

        codex_url = f"sqlite:///{self.data_dir / 'codex.sqlite'}"
        self.codex_engine = codex_db.make_engine(codex_url)
        codex_db.Base.metadata.create_all(self.codex_engine)
        self.codex_sf = codex_db.make_session_factory(self.codex_engine)
        self.owner_id, self.default_story_id = (
            _seed_demo_novel(self.codex_sf) if seed_demo else (1, 0)
        )

        self.cover_store = CoverStore(self.data_dir / "cover_data")
        self.pub_store = PublishDeskStore(
            self.data_dir / "publish_data", allowed_cover_roots=[self.cover_store.exports_dir]
        )
        self._codex_verify = build_codex_verifier(self.codex_sf)

        self.state = StateStore(
            self.data_dir / "mega_state.sqlite", pack_roots=self.pack.all_roots()
        )
        self.handlers = {
            **build_codex_tool_handlers(self.codex_sf, owner_id=self.owner_id),
            **build_cover_handlers(self.cover_store),
            **build_publish_tool_handlers(self.pub_store),
        }
        self.gateway = PolicyGateway(
            self.pack,
            self.state,
            handlers=self.handlers,
            changeset_verifier=self._verify_changeset,
        )
        self.scoped_gateway = _ScopedGatewayProxy(self.gateway, self.state, self.scopes, self._lock)
        self._sessions: OrderedDict[str, str] = OrderedDict()
        self.qwen_base_url = (qwen_base_url or os.environ.get("SOV_QWEN_BASE_URL") or "").strip()
        self.qwen_model = os.environ.get("SOV_QWEN_MODEL") or qwen_model

    def close(self) -> None:
        with self._lock:
            self.gateway.close()
            self.state.close()
            self.pub_store.close()
            self.cover_store.close()
            self.codex_engine.dispose()

    def _verify_changeset(self, changeset_id: str, scope: str) -> bool:
        if scope.startswith("book:"):
            return self._codex_verify(changeset_id, scope)
        if scope == "cover:new":
            # Strictly verify only a cover.create_project changeset (never arbitrary cover edits).
            with self.cover_store._lock:
                row = self.cover_store.changesets.conn.execute(
                    "SELECT 1 FROM agent_changesets WHERE changeset_id=? AND tool_name='cover.create_project' AND status='applied'",
                    (changeset_id,),
                ).fetchone()
                return row is not None
        if scope.startswith("cover:"):
            return self.cover_store.changesets.verify_applied(changeset_id, scope)
        if scope.startswith("release:"):
            return self.pub_store.verify_applied(changeset_id, scope)
        return False

    def session_for(self, scope: str, *, lane: str = "qwen-aule-local") -> str:
        if lane not in ALLOWED_LANES:
            raise ValueError(f"Unsupported lane: {lane!r}")
        self.scopes.validate_scope_syntax(scope)
        with self._lock:
            sid = self._sessions.get(scope)
            if sid is None:
                sess = self.state.create_session(
                    self.pack.expert_id,
                    active_lane=lane,
                    pack_sha256=self.pack.pack_sha256,
                    scope=scope,
                )
                sid = str(sess["session_id"])
                self._sessions[scope] = sid
                if len(self._sessions) > _MAX_CACHED_SESSIONS:
                    self._sessions.popitem(last=False)
            else:
                self._sessions.move_to_end(scope)
                if self.state.get_session(sid).get("active_lane") != lane:
                    self.state.update_session_lane(sid, lane)
            return sid

    def call_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        scope: str = "",
        lane: str = "qwen-aule-local",
        confirmation_ticket_id: str | None = None,
    ) -> dict[str, Any]:
        if lane not in ALLOWED_LANES:
            raise ValueError(f"Unsupported lane: {lane!r}")
        with self._lock:
            try:
                self.scopes.validate_call(tool_name, args, scope)
            except ValueError as exc:
                self.scoped_gateway.audit_scope_denial(
                    "direct", lane, tool_name, args, scope, str(exc)
                )
                raise
            sid = self.session_for(scope, lane=lane)
            return self.gateway.call_tool(
                tool_name,
                args,
                session_id=sid,
                lane=lane,
                confirmation_ticket_id=confirmation_ticket_id,
            )

    def read_ui_resource(self, uri: str, *, scope: str = "") -> str:
        with self._lock:
            sid = self.session_for(scope, lane="qwen-aule-local")
            raw = self.gateway.handle_mcp_request(
                json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri}}
                ),
                session_id=sid,
                lane="qwen-aule-local",
            )
            parsed = json.loads(raw or "{}")
            if "error" in parsed:
                raise KeyError(parsed["error"].get("message", uri))
            return str(parsed["result"]["contents"][0]["text"])

    def list_confirmations(self, status: str | None = "pending") -> list[dict[str, Any]]:
        with self._lock:
            return self.state.list_confirmations(status=status)

    def decide_confirmation(
        self,
        ticket_id: str,
        *,
        decision: str,
        resolved_by: str = "local-owner",
        note: str = "",
    ) -> dict[str, Any]:
        """Atomically resolve a pending Tier-2 ticket (single-use) and replay exact stored args if approved."""
        if decision not in ("approved", "rejected", "denied"):
            raise ValueError("decision must be 'approved', 'rejected', or 'denied'")
        state_decision = "approved" if decision == "approved" else "denied"
        with self._lock:
            ticket = self.state.get_confirmation(ticket_id)
            if ticket is None:
                raise KeyError(f"Unknown confirmation ticket: {ticket_id}")
            if str(ticket.get("status")) != "pending":
                raise ValueError(
                    f"Confirmation ticket {ticket_id} is already {ticket.get('status')}"
                )
            resolved = self.state.resolve_confirmation(
                ticket_id, decision=state_decision, resolved_by=resolved_by, note=note
            )
            execution: dict[str, Any] | None = None
            if decision == "approved":
                sess = self.state.get_session(str(ticket["session_id"]))
                lane = str(sess.get("active_lane") or "qwen-aule-local")
                try:
                    execution = self.gateway.call_tool(
                        str(ticket["tool_name"]),
                        json.loads(str(ticket["args_json"])),
                        session_id=str(ticket["session_id"]),
                        lane=lane,
                        confirmation_ticket_id=ticket_id,
                    )
                except Exception as exc:
                    execution = {"ok": False, "status": "EXECUTION_ERROR", "error": str(exc)}
            return {"ticket": resolved, "execution": execution}

    def handle_prompt(
        self, message: str, *, scope: str = "", lane: str = "qwen-aule-local"
    ) -> dict[str, Any]:
        """Run a user prompt via local Qwen ACP (network outside lock) or deterministic shell router."""
        if lane not in ALLOWED_LANES:
            raise ValueError(f"Unsupported lane: {lane!r}")
        with self._lock:
            prev_lane = (
                str(self.state.get_session(self._sessions[scope]).get("active_lane"))
                if scope in self._sessions
                else lane
            )
            sid = self.session_for(scope, lane=lane)
            handoff_brief = self.state.build_handoff_brief(sid) if lane != prev_lane else ""
            qwen_url, qwen_model = self.qwen_base_url, self.qwen_model
        if qwen_url and lane == "qwen-aule-local":
            agent = LocalAcpAgent(
                pack=self.pack,
                state=self.state,
                gateway=self.scoped_gateway,  # type: ignore[arg-type]
                broker=LocalBrokerConfig(base_url=qwen_url, model=qwen_model),
                lane_id=lane,
            )
            res = agent.handle_rpc(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": message}]},
            )
            return {
                "lane": lane,
                "mode": "acp_local_qwen",
                "handoff_brief": handoff_brief,
                "reply": str(res.get("reply") or ""),
                "tool_result": res,
            }
        with self._lock:
            return self._route_deterministic(
                message, scope=scope, lane=lane, sid=sid, handoff_brief=handoff_brief
            )

    def _plan_deterministic_call(
        self, message: str, fallback_scope: str
    ) -> tuple[str, dict[str, Any], str]:
        low = message.strip().lower()
        story_id = self.default_story_id
        if story_id > 0 and ("brief" in low or "export" in low):
            return "codex.export_book_brief", {"story_id": story_id}, f"book:{story_id}"
        projs = self.cover_store.list_projects()
        if projs and "google" in low and ("art" in low or "cover" in low):
            pid = projs[0]["project_id"]
            return (
                "cover.generate_art_google",
                {"project_id": pid, "prompt": message.strip()},
                f"cover:{pid}",
            )
        if projs:
            palettes = {
                "crimson": ("crimson_noir", "#1A0A10"),
                "emerald": ("emerald_fog", "#0C201C"),
                "midnight": ("midnight_gold", "#0E162A"),
            }
            for key, (pal, bg) in palettes.items():
                if key in low:
                    pid = projs[0]["project_id"]
                    return (
                        "cover.update_layout",
                        {
                            "project_id": pid,
                            "patch": {"palette": pal, "bg_hex": bg},
                            "regenerate_procedural": True,
                        },
                        f"cover:{pid}",
                    )
        return (
            "codex.list_stories",
            {},
            fallback_scope or (f"book:{story_id}" if story_id > 0 else ""),
        )

    def _route_deterministic(
        self, message: str, *, scope: str, lane: str, sid: str, handoff_brief: str
    ) -> dict[str, Any]:
        self.state.append_turn(sid, "user", lane, message)
        tool_name, args, eff_scope = self._plan_deterministic_call(message, scope)
        out = self.call_tool(tool_name, args, scope=eff_scope, lane=lane)
        status = str(out.get("status") or "")
        if status == "REQUIRES_CONFIRMATION":
            reply = f"Queued Tier-2 approval ticket {out.get('ticket_id')} for {tool_name}."
        elif out.get("ok"):
            reply = f"[{lane}] Executed {tool_name} ({status})."
        else:
            reply = f"[{lane}] {tool_name} returned {status}: {out.get('error', '')}"
        self.state.append_turn(
            sid, "assistant", lane, reply, tool_calls=[{"tool": tool_name, "status": status}]
        )
        return {
            "lane": lane,
            "mode": "deterministic_router",
            "handoff_brief": handoff_brief,
            "tool": tool_name,
            "reply": reply,
            "gateway": out,
        }

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            q_host = (
                urllib.parse.urlsplit(self.qwen_base_url).hostname if self.qwen_base_url else ""
            )
            return {
                "composed_expert_id": self.pack.expert_id,
                "pack_sha256": self.pack.pack_sha256[:16],
                "packs": self.pack_manifests,
                "qwen_configured": bool(self.qwen_base_url),
                "qwen_status": {
                    "configured": bool(self.qwen_base_url),
                    "model": self.qwen_model,
                    "host": q_host or "",
                },
                "tools": sorted(set(self.handlers) | set(self.pack.tools)),
                "ui_resources": [
                    {"uri": u.uri, "name": u.name, "description": u.description}
                    for u in self.pack.ui_resources.values()
                ],
                "default_story_id": self.default_story_id,
                "covers": [
                    {
                        "project_id": p["project_id"],
                        "title": p["brief"]["title"],
                        "palette": p["layout"]["palette"],
                    }
                    for p in self.cover_store.list_projects()[:10]
                ],
                "pending_approvals": self.state.list_confirmations(status="pending"),
                "audit_tail": self.state.tail_audit(limit=25),
            }
