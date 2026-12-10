"""Host-locked scoped gateway proxy & real bwrap-sandboxed ACP lane runner for sov-shell."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from sov_expert.acp import LocalAcpAgent, run_session_turn, switch_session_lane
from sov_expert.config import LocalBrokerConfig, RouterConfig, SubscriptionDisabledError
from sov_expert.gateway import PolicyGateway, canonical_args
from sov_expert.pack import ExpertPack
from sov_expert.state import StateStore

from sov_shell.plugins import ScopeRegistry


class ScopedGatewayProxy:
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
        self,
        session_id: str,
        lane: str,
        tool_name: str,
        args: dict[str, Any],
        scope: str,
        msg: str,
        *,
        decision: str = "DENIED_SCOPE",
    ) -> None:
        _, digest = canonical_args(args)
        self._state.record_audit(
            expert_id=self._gateway.pack.expert_id,
            scope=scope,
            session_id=session_id,
            lane=lane,
            tool_name=tool_name,
            data_class="scope_guard",
            decision=decision,
            args_sha256=digest,
            detail=msg[:240],
        )

    def _check_session_lane(self, sess: dict[str, Any], lane: str) -> None:
        active = str(sess.get("active_lane") or "")
        if active and active != lane:
            raise PermissionError(f"Session lane mismatch: active={active!r}, caller={lane!r}")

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
                self._check_session_lane(sess, lane)
                self._scopes.validate_call(tool_name, args, scope)
            except PermissionError as exc:
                self.audit_scope_denial(
                    session_id, lane, tool_name, args, scope, str(exc), decision="DENIED_LANE"
                )
                return {"ok": False, "status": "DENIED_LANE", "error": str(exc)}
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
                err = self._validate_mcp_tool_call(parsed, session_id=session_id, lane=lane)
                if err is not None:
                    return err
            return self._gateway.handle_mcp_request(
                json.dumps(parsed), session_id=session_id, lane=lane
            )

    def _validate_mcp_tool_call(
        self, parsed: dict[str, Any], *, session_id: str, lane: str
    ) -> str | None:
        raw_params = parsed.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        tname = str(params.get("name") or "")
        raw_args = params.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        scope = ""
        try:
            sess = self._state.get_session(session_id)
            scope = str(sess.get("scope") or "")
            self._check_session_lane(sess, lane)
            self._scopes.validate_call(tname, args, scope)
        except (KeyError, ValueError, PermissionError) as exc:
            if isinstance(exc, PermissionError):
                self.audit_scope_denial(
                    session_id, lane, tname, args, scope, str(exc), decision="DENIED_LANE"
                )
            elif isinstance(exc, ValueError):
                self.audit_scope_denial(session_id, lane, tname, args, scope, str(exc))
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": parsed.get("id"),
                    "error": {"code": -32602, "message": str(exc)},
                }
            )
        parsed["params"] = {"name": tname, "arguments": args}
        return None

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._gateway.list_tools()

    def list_resources(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._gateway.list_resources()

    def close(self) -> None:
        with self._lock:
            self._gateway.close()


def run_local_qwen_turn(
    *,
    pack: ExpertPack,
    state: StateStore,
    scoped_gateway: ScopedGatewayProxy,
    session_id: str,
    lane: str,
    message: str,
    qwen_url: str,
    qwen_model: str,
    handoff_brief: str,
) -> dict[str, Any]:
    agent = LocalAcpAgent(
        pack=pack,
        state=state,
        gateway=scoped_gateway,  # type: ignore[arg-type]
        broker=LocalBrokerConfig(base_url=qwen_url, model=qwen_model),
        lane_id=lane,
    )
    res = agent.handle_rpc(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": message}]},
    )
    return {
        "lane": lane,
        "mode": "acp_local_qwen",
        "handoff_brief": handoff_brief,
        "reply": str(res.get("reply") or ""),
        "tool_result": res,
    }


def run_subscription_acp_turn(
    *,
    pack: ExpertPack,
    state: StateStore,
    scoped_gateway: ScopedGatewayProxy,
    router: RouterConfig,
    session_id: str,
    lane: str,
    message: str,
    confirmation_ticket_id: str | None = None,
    ro_files: tuple[Path, ...] = (),
    allowed_ro_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Fail-closed sandboxed subscription escalation via sov-expert RouterConfig + SandboxedAcpHost."""
    if lane not in router.subscription_lanes or lane not in router.enabled_subscriptions:
        raise SubscriptionDisabledError(
            f"Subscription lane {lane!r} is disabled (enabled_subscriptions={list(router.enabled_subscriptions)})"
        )
    switched = switch_session_lane(state, router, session_id, lane, pack=pack, handshake=False)
    out = run_session_turn(
        pack=pack,
        state=state,
        gateway=scoped_gateway,  # type: ignore[arg-type]
        router=router,
        session_id=session_id,
        message=message,
        confirmation_ticket_id=confirmation_ticket_id,
        ro_files=ro_files,
        allowed_ro_roots=allowed_ro_roots,
    )
    return {
        "lane": lane,
        "mode": "acp_sandboxed_subscription",
        "handoff_brief": str(switched.get("handoff_brief") or ""),
        "reply": str(out.get("reply") or ""),
        "tool_result": out,
    }
