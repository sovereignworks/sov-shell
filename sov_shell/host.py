"""Composed Mega-App host mounting CODEX + Cover Studio + Publishing under one sov-expert PolicyGateway.

Designed for single-worker local / Tailscale personal deployment.
"""

from __future__ import annotations

import json
import os
import re
import threading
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
from sov_expert.gateway import PolicyGateway
from sov_expert.state import StateStore
from sov_pub_kit.sov_bridge import PublishDeskStore, build_publish_tool_handlers

ALLOWED_LANES = frozenset({"qwen-aule-local", "claude-opus-5-5", "codex-5-4", "agy"})
_SCOPE_RE = re.compile(
    r"^(?:|book:[1-9][0-9]{0,9}|cover:new|cover:cov_[a-f0-9]{10}|release:[a-zA-Z0-9_-]{1,48})$"
)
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


_SCOPELESS_READ_TOOLS = frozenset(
    {"codex.list_stories", "cover.list_projects", "cover.inspect_geometry"}
)
_BOOK_OR_RELEASE_TOOLS = frozenset({"publish.compile_interior", "publish.compile_epub"})


_TOOL_SCOPE_MAP = (
    ("codex.", "book:", "story_id"),
    ("cover.", "cover:cov_", "project_id"),
    ("publish.", "release:", "release_id"),
)


def _check_family_scope(tool_name: str, args: dict[str, Any], scope: str) -> None:
    for t_pref, s_pref, arg_key in _TOOL_SCOPE_MAP:
        if tool_name.startswith(t_pref):
            expected_prefix = s_pref.split(":", 1)[0] + ":"
            if not scope.startswith(s_pref) or f"{expected_prefix}{args.get(arg_key)}" != scope:
                raise ValueError(
                    f"{tool_name} requires matching {expected_prefix}<{arg_key}> scope"
                )
            return
    raise ValueError(f"Tool {tool_name!r} has no scope binding")


def _validate_scope_and_args(tool_name: str, args: dict[str, Any], scope: str) -> None:
    if not _SCOPE_RE.fullmatch(scope):
        raise ValueError(f"Invalid work-product scope: {scope!r}")
    if tool_name in _SCOPELESS_READ_TOOLS:
        return
    if tool_name == "cover.create_project":
        if scope != "cover:new":
            raise ValueError("cover.create_project requires scope 'cover:new'")
        return
    if scope == "cover:new" or not scope:
        raise ValueError(f"Tool {tool_name!r} requires a bound work-product scope, got {scope!r}")
    if tool_name in _BOOK_OR_RELEASE_TOOLS:
        if not scope.startswith(("book:", "release:")):
            raise ValueError(f"{tool_name} requires book:* or release:* scope")
        return
    _check_family_scope(tool_name, args, scope)


class _ScopedGatewayProxy:
    """Enforces _validate_scope_and_args on EVERY gateway call including LocalAcpAgent."""

    def __init__(self, gateway: PolicyGateway, state: StateStore) -> None:
        self._gateway = gateway
        self._state = state

    def call_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        session_id: str,
        lane: str,
        confirmation_ticket_id: str | None = None,
    ) -> dict[str, Any]:
        sess = self._state.get_session(session_id)
        _validate_scope_and_args(tool_name, args, str(sess.get("scope") or ""))
        return self._gateway.call_tool(
            tool_name,
            args,
            session_id=session_id,
            lane=lane,
            confirmation_ticket_id=confirmation_ticket_id,
        )

    def handle_mcp_request(self, raw: str, *, session_id: str, lane: str) -> str | None:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("method") == "tools/call":
            raw_params = parsed.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            tname = str(params.get("name") or "")
            raw_args = params.get("arguments")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            sess = self._state.get_session(session_id)
            _validate_scope_and_args(tname, args, str(sess.get("scope") or ""))
        return self._gateway.handle_mcp_request(raw, session_id=session_id, lane=lane)

    def close(self) -> None:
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
        self.scoped_gateway = _ScopedGatewayProxy(self.gateway, self.state)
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
        if not _SCOPE_RE.fullmatch(scope):
            raise ValueError(f"Invalid scope: {scope!r}")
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
        _validate_scope_and_args(tool_name, args, scope)
        with self._lock:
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
        if "brief" in low or "export" in low:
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
        return "codex.list_stories", {}, fallback_scope or f"book:{story_id}"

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
            return {
                "composed_expert_id": self.pack.expert_id,
                "pack_sha256": self.pack.pack_sha256[:16],
                "qwen_configured": bool(self.qwen_base_url),
                "tools": sorted(self.handlers),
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
