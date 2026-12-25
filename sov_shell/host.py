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
from sov_expert.compose import compose_packs
from sov_expert.config import RouterConfig, SubscriptionDisabledError, load_router_config
from sov_expert.gateway import PolicyGateway
from sov_expert.state import StateStore
from sov_pub_kit.sov_bridge import PublishDeskStore, build_publish_tool_handlers

from sov_shell.acp_bridge import (
    ScopedGatewayProxy,
    run_local_qwen_turn,
    run_subscription_acp_turn,
)
from sov_shell.agent_native import ensure_codex_v1_1_columns
from sov_shell.bridge import AppBridgeRegistry
from sov_shell.coach import run_coach_pro_turn
from sov_shell.plugins import load_pack_metadata
from sov_shell.vault import UnifiedVault

ALLOWED_LANES = frozenset(
    {"qwen-aule-local", "story-coach-pro", "claude-opus-5-5", "codex-5-4", "agy"}
)
_MAX_CACHED_SESSIONS = 64


def _default_pack_roots() -> tuple[Path, ...]:
    raw_root = os.environ.get("SOV_REPOS_ROOT", "").strip()
    root = (
        Path(raw_root).expanduser().resolve() if raw_root else Path(__file__).resolve().parents[2]
    )
    return (
        root / "the-infinite-codex" / "packs" / "codex-sage",
        root / "sov-cover" / "packs" / "cover-studio",
        root / "sov-pub-kit" / "packs" / "publish-desk",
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
        else [p.resolve() for p in _default_pack_roots()]
    )
    extra = [
        Path(p.strip()).resolve()
        for p in os.environ.get("SOV_SHELL_EXTRA_PACKS", "").split(os.pathsep)
        if p.strip()
    ]
    return base + extra


def _seed_demo_novel(sf: Any) -> tuple[int, int]:
    """Seed one demo novel on first boot for local dogfooding."""
    with sf() as s:
        st = (
            s.query(codex_db.Story)
            .filter_by(archived=False)
            .order_by(codex_db.Story.id.asc())
            .first()
        )
        if st is not None:
            return int(st.owner_id), int(st.id)
        existing_u = s.query(codex_db.User).filter_by(username="writer").first()
        u = existing_u or codex_db.User(
            username="writer",
            display_name="A. Writer",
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
        qwen_model: str = "qwen4-35b-a3b",
        router: RouterConfig | None = None,
        router_config_path: str | Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.pack_dirs = _resolve_pack_dirs(pack_dirs)
        self.pack = compose_packs(self.pack_dirs)
        self.pack_manifests, self.scopes, self.widget_rules, self.quick_actions = (
            load_pack_metadata(self.pack_dirs)
        )
        cfg_path = router_config_path or os.environ.get("SOV_SHELL_ROUTER_CONFIG") or None
        self.router = router or load_router_config(cfg_path)
        self._allowed_lanes = ALLOWED_LANES | frozenset(self.router.subscription_lanes)

        self.codex_engine = codex_db.make_engine(f"sqlite:///{self.data_dir / 'codex.sqlite'}")
        codex_db.Base.metadata.create_all(self.codex_engine)
        ensure_codex_v1_1_columns(self.codex_engine)
        self.codex_sf = codex_db.make_session_factory(self.codex_engine)
        self.owner_id, self.default_story_id = (
            _seed_demo_novel(self.codex_sf) if seed_demo else (1, 0)
        )

        self.cover_store = CoverStore(self.data_dir / "cover_data")
        self.vault = UnifiedVault(self.data_dir / "vault.sqlite")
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
        self.scoped_gateway = ScopedGatewayProxy(self.gateway, self.state, self.scopes, self._lock)
        self.bridge = AppBridgeRegistry()
        self._sessions: OrderedDict[str, str] = OrderedDict()
        self._session_locks: dict[str, threading.RLock] = {}
        self.qwen_base_url = (qwen_base_url or os.environ.get("SOV_QWEN_BASE_URL") or "").strip()
        self.qwen_model = os.environ.get("SOV_QWEN_MODEL") or qwen_model
        self.coach_cfg = (
            (os.environ.get("SOV_COACH_AGENT_URL") or "").strip(),
            (os.environ.get("SOV_COACH_AGENT_TOKEN_FILE") or "").strip(),
            (os.environ.get("SOV_COACH_AGENT_MODEL") or "blueprint_architect").strip(),
        )

    def close(self) -> None:
        with self._lock:
            self.gateway.close()
            self.state.close()
            self.pub_store.close()
            self.vault.close()
            self.cover_store.close()
            self.codex_engine.dispose()

    def _verify_changeset(self, changeset_id: str, scope: str) -> bool:
        if scope.startswith("book:"):
            return self._codex_verify(changeset_id, scope)
        if scope == "cover:new":
            with self.cover_store._lock:
                return (
                    self.cover_store.changesets.conn.execute(
                        "SELECT 1 FROM agent_changesets WHERE changeset_id=? AND tool_name='cover.create_project' AND status='applied'",
                        (changeset_id,),
                    ).fetchone()
                    is not None
                )
        if scope.startswith("cover:"):
            return self.cover_store.changesets.verify_applied(changeset_id, scope)
        return (
            self.pub_store.verify_applied(changeset_id, scope)
            if scope.startswith("release:")
            else False
        )

    def _coach_pro_enabled(self) -> bool:
        return bool(self.coach_cfg[0] and self.coach_cfg[1] and Path(self.coach_cfg[1]).is_file())

    def _check_lane_enabled(self, lane: str) -> None:
        if lane == "qwen-aule-local":
            return
        if lane == "story-coach-pro":
            if not self._coach_pro_enabled():
                raise PermissionError("High-end Story Coach lane is not configured on this server")
            return
        if lane not in self._allowed_lanes:
            raise ValueError(f"Unsupported lane: {lane!r}")
        if (
            lane not in self.router.subscription_lanes
            or lane not in self.router.enabled_subscriptions
        ):
            raise SubscriptionDisabledError(
                f"Subscription lane {lane!r} is disabled (enabled_subscriptions={list(self.router.enabled_subscriptions)})"
            )

    def _session_lock(self, sid: str) -> threading.RLock:
        with self._lock:
            return self._session_locks.setdefault(sid, threading.RLock())

    def session_for(
        self, scope: str, *, lane: str = "qwen-aule-local", update_lane: bool = True
    ) -> str:
        self._check_lane_enabled(lane)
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
                if update_lane and self.state.get_session(sid).get("active_lane") != lane:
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
        self._check_lane_enabled(lane)
        with self._lock:
            try:
                self.scopes.validate_call(tool_name, args, scope)
            except ValueError as exc:
                self.scoped_gateway.audit_scope_denial(
                    "direct", lane, tool_name, args, scope, str(exc)
                )
                raise
            sid = self.session_for(scope, lane=lane, update_lane=False)
        with self._session_lock(sid), self._lock:
            if self.state.get_session(sid).get("active_lane") != lane:
                self.state.update_session_lane(sid, lane)
            out = self.gateway.call_tool(
                tool_name,
                args,
                session_id=sid,
                lane=lane,
                confirmation_ticket_id=confirmation_ticket_id,
            )
        if (bus := getattr(self, "event_bus", None)) is not None:
            bus.publish(
                "command_executed",
                command=tool_name,
                scope=scope,
                detail={"ok": bool(out.get("ok"))},
            )
        return out

    def issue_bridge_session(
        self, widget_uri: str, frame_id: str, *, bound_scope: str = ""
    ) -> dict[str, Any]:
        with self._lock:
            return self.bridge.issue_session(
                widget_uri=widget_uri,
                frame_id=frame_id,
                bound_scope=bound_scope,
                pack=self.pack,
                widget_rules=self.widget_rules,
                pack_manifests=self.pack_manifests,
                scopes=self.scopes,
            )

    def revoke_bridge_session(
        self, *, bridge_token: str = "", frame_id: str = ""
    ) -> dict[str, Any]:
        revoked = int(self.bridge.revoke_session(bridge_token, frame_id=frame_id))
        return {"ok": True, "revoked": revoked, "active_sessions": self.bridge.active_count()}

    def call_bridge_tool(
        self,
        *,
        bridge_token: str,
        frame_id: str,
        widget_uri: str,
        tool_name: str,
        args: dict[str, Any],
        scope: str = "",
    ) -> dict[str, Any]:
        """Atomically authorize & execute an AppBridge widget call under fixed local lane."""
        lane = "qwen-aule-local"
        try:
            with self._lock:
                self.bridge.authorize_call(
                    bridge_token=bridge_token,
                    frame_id=frame_id,
                    widget_uri=widget_uri,
                    tool_name=tool_name,
                    arguments=args,
                    scope=scope,
                    pack=self.pack,
                    scopes=self.scopes,
                )
                sid = self.session_for(scope, lane=lane, update_lane=False)
        except (PermissionError, ValueError) as exc:
            safe_args = {k: str(v)[:120] for k, v in list(args.items())[:16]}
            self.scoped_gateway.audit_scope_denial(
                f"bridge:{frame_id[:48]}", lane, tool_name, safe_args, scope, str(exc)
            )
            raise
        with self._session_lock(sid), self._lock:
            # Re-verify under the execution lock so revocation/pack change cannot race execution.
            self.bridge.authorize_call(
                bridge_token=bridge_token,
                frame_id=frame_id,
                widget_uri=widget_uri,
                tool_name=tool_name,
                arguments=args,
                scope=scope,
                pack=self.pack,
                scopes=self.scopes,
            )
            return self.gateway.call_tool(tool_name, args, session_id=sid, lane=lane)

    def read_ui_resource(self, uri: str, *, scope: str = "") -> str:
        with self._lock:
            sid = self.session_for(scope, lane="qwen-aule-local", update_lane=False)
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
        self,
        message: str,
        *,
        scope: str = "",
        lane: str = "qwen-aule-local",
        confirmation_ticket_id: str | None = None,
        ro_files: tuple[Path, ...] = (),
        allowed_ro_roots: tuple[Path, ...] = (),
    ) -> dict[str, Any]:
        """Run prompt via local Qwen ACP, fail-closed sandboxed subscription ACP, or local fallback."""
        self._check_lane_enabled(lane)
        sid = self.session_for(scope, lane=lane, update_lane=False)
        with self._session_lock(sid):
            if lane == "story-coach-pro":
                return run_coach_pro_turn(
                    state=self.state,
                    session_id=sid,
                    lane=lane,
                    message=message,
                    agent_url=self.coach_cfg[0],
                    token_file=self.coach_cfg[1],
                    model_hint=self.coach_cfg[2],
                )
            if lane != "qwen-aule-local":
                return run_subscription_acp_turn(
                    pack=self.pack,
                    state=self.state,
                    scoped_gateway=self.scoped_gateway,
                    router=self.router,
                    session_id=sid,
                    lane=lane,
                    message=message,
                    confirmation_ticket_id=confirmation_ticket_id,
                    ro_files=ro_files,
                    allowed_ro_roots=allowed_ro_roots,
                )
            with self._lock:
                prev_lane = str(self.state.get_session(sid).get("active_lane") or lane)
                handoff_brief = self.state.build_handoff_brief(sid) if lane != prev_lane else ""
                if lane != prev_lane:
                    self.state.update_session_lane(sid, lane)
                qwen_url, qwen_model = self.qwen_base_url, self.qwen_model
            if qwen_url:
                return run_local_qwen_turn(
                    pack=self.pack,
                    state=self.state,
                    scoped_gateway=self.scoped_gateway,
                    session_id=sid,
                    lane=lane,
                    message=message,
                    qwen_url=qwen_url,
                    qwen_model=qwen_model,
                    handoff_brief=handoff_brief,
                )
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
        with self._lock:
            self.state.append_turn(sid, "user", lane, message)
            tool_name, args, eff_scope = self._plan_deterministic_call(message, scope)
        # Never hold self._lock while invoking call_tool (preserves strict session_lock -> host_lock order).
        out = self.call_tool(tool_name, args, scope=eff_scope, lane=lane)
        status = str(out.get("status") or "")
        if status == "REQUIRES_CONFIRMATION":
            reply = f"Queued Tier-2 approval ticket {out.get('ticket_id')} for {tool_name}."
        elif out.get("ok"):
            reply = f"[{lane}] Executed {tool_name} ({status})."
        else:
            reply = f"[{lane}] {tool_name} returned {status}: {out.get('error', '')}"
        with self._lock:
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
                "widget_rules": self.widget_rules,
                "quick_actions": self.quick_actions,
                "enabled_subscriptions": list(self.router.enabled_subscriptions),
                "coach_pro": {
                    "configured": self._coach_pro_enabled(),
                    "model": self.coach_cfg[2] if self._coach_pro_enabled() else "",
                },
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
