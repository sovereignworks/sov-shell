"""Defense-in-depth AppBridge session binding, TTL, schema validation, and per-tab revocation."""

from __future__ import annotations

import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from sov_expert.pack import ExpertPack

from sov_shell.plugins import ScopeRegistry

_FRAME_ID_RE = re.compile(r"^[a-zA-Z0-9_:-]{1,96}$")
_MAX_BRIDGE_SESSIONS = 128
_ABS_TTL_S = 1800.0
_IDLE_TTL_S = 600.0

_BUILTIN_WIDGET_ALLOWED: dict[str, frozenset[str]] = {
    "ui://codex-sage/story-card": frozenset({"codex.undo"}),
    "ui://cover-studio/preview": frozenset({"cover.undo"}),
    "ui://publish-desk/release-card": frozenset({"publish.undo"}),
}


@dataclass
class AppBridgeSession:
    bridge_token: str
    frame_id: str
    widget_uri: str
    expert_id: str
    pack_sha256: str
    composed_sha256: str
    allowed_tools: frozenset[str]
    bound_scope: str
    created_at: float
    last_used_at: float


def _check_json_type(val: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(val, str)
    if expected == "integer":
        return type(val) is int
    if expected == "number":
        return isinstance(val, (int, float)) and type(val) is not bool and math.isfinite(val)
    if expected == "boolean":
        return type(val) is bool
    if expected == "array":
        return isinstance(val, list)
    if expected == "object":
        return isinstance(val, dict)
    return False


def validate_tool_payload(schema: dict[str, Any] | None, arguments: Any) -> None:
    """Fail-closed per-call payload validation (required keys, strict properties, finite types)."""
    if not isinstance(arguments, dict):
        raise ValueError("AppBridge tool arguments must be a JSON object")
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        raise ValueError("AppBridge tool lacks a valid JSON Schema properties declaration")
    raw_req = schema.get("required", [])
    if not isinstance(raw_req, list) or not all(isinstance(k, str) for k in raw_req):
        raise ValueError("AppBridge tool schema has invalid required list")
    for key in raw_req:
        if key not in arguments:
            raise ValueError(f"AppBridge payload missing required field {key!r}")
    props: dict[str, Any] = schema["properties"]
    extra = sorted(set(arguments) - set(props))
    if extra:
        raise ValueError(f"AppBridge payload contains undeclared fields: {extra}")
    for key, val in arguments.items():
        spec = props.get(key)
        expected = spec.get("type") if isinstance(spec, dict) else None
        if not isinstance(expected, str) or not _check_json_type(val, expected):
            raise ValueError(f"AppBridge payload field {key!r} failed schema type {expected!r}")


def _resolve_widget_owner(
    widget_uri: str, pack_manifests: list[dict[str, Any]]
) -> tuple[str, str, frozenset[str]]:
    for meta in pack_manifests:
        eid = str(meta.get("expert_id") or "")
        if (
            eid
            and widget_uri.startswith(f"ui://{eid}/")
            and widget_uri in (meta.get("ui_resources") or [])
        ):
            owned = frozenset(str(t) for t in (meta.get("tools") or []))
            return eid, str(meta.get("pack_sha256") or ""), owned
    raise PermissionError(f"Widget URI {widget_uri!r} has no validated owning pack manifest")


def _resolve_allowed_tools(
    widget_uri: str,
    expert_id: str,
    owned_tools: frozenset[str],
    pack: ExpertPack,
    widget_rules: dict[str, dict[str, Any]],
) -> frozenset[str]:
    if widget_uri in widget_rules:
        raw = frozenset(str(t) for t in widget_rules[widget_uri].get("allowed_tools") or [])
    elif widget_uri in _BUILTIN_WIDGET_ALLOWED:
        raw = _BUILTIN_WIDGET_ALLOWED[widget_uri]
    else:
        raise PermissionError(f"Widget URI {widget_uri!r} has no declared AppBridge allowlist")
    for tname in raw:
        spec = pack.tools.get(tname)
        if spec is None or pack.policy.rules.get(tname) != "allow":
            raise PermissionError(f"Widget tool {tname!r} is not an 'allow' policy tool")
        if tname not in owned_tools:
            raise PermissionError(f"Widget tool {tname!r} is not owned by pack {expert_id!r}")
    return raw


class AppBridgeRegistry:
    """Tracks mounted iframe sessions with per-tab frame+manifest+scope binding and TTL."""

    def __init__(self, *, abs_ttl_s: float = _ABS_TTL_S, idle_ttl_s: float = _IDLE_TTL_S) -> None:
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, AppBridgeSession] = OrderedDict()
        self._abs_ttl_s = abs_ttl_s
        self._idle_ttl_s = idle_ttl_s

    def _revoke_frame_locked(self, frame_id: str) -> int:
        victims = [tok for tok, s in self._sessions.items() if s.frame_id == frame_id]
        for tok in victims:
            self._sessions.pop(tok, None)
        return len(victims)

    def issue_session(
        self,
        *,
        widget_uri: str,
        frame_id: str,
        bound_scope: str = "",
        pack: ExpertPack,
        widget_rules: dict[str, dict[str, Any]],
        pack_manifests: list[dict[str, Any]],
        scopes: ScopeRegistry,
    ) -> dict[str, Any]:
        if not _FRAME_ID_RE.fullmatch(frame_id or ""):
            raise ValueError("Invalid AppBridge frame_id")
        if widget_uri not in pack.ui_resources:
            raise KeyError(f"Unknown widget URI: {widget_uri}")
        scopes.validate_scope_syntax(bound_scope)
        expert_id, pack_sha, owned_tools = _resolve_widget_owner(widget_uri, pack_manifests)
        allowed = _resolve_allowed_tools(widget_uri, expert_id, owned_tools, pack, widget_rules)
        if not bound_scope and any(not scopes.is_scopeless(t) for t in allowed):
            raise ValueError(f"bound_scope is required for scoped widget {widget_uri!r}")
        now = time.monotonic()
        token = f"brg_{secrets.token_urlsafe(24)}"
        sess = AppBridgeSession(
            bridge_token=token,
            frame_id=frame_id,
            widget_uri=widget_uri,
            expert_id=expert_id,
            pack_sha256=pack_sha,
            composed_sha256=pack.pack_sha256,
            allowed_tools=allowed,
            bound_scope=bound_scope,
            created_at=now,
            last_used_at=now,
        )
        with self._lock:
            self._revoke_frame_locked(frame_id)
            self._sessions[token] = sess
            if len(self._sessions) > _MAX_BRIDGE_SESSIONS:
                self._sessions.popitem(last=False)
        return {
            "bridge_token": token,
            "frame_id": frame_id,
            "widget_uri": widget_uri,
            "expert_id": expert_id,
            "bound_scope": bound_scope,
            "pack_sha256": pack_sha,
            "allowed_tools": sorted(allowed),
        }

    def revoke_session(self, bridge_token: str, *, frame_id: str = "") -> bool:
        """Revoke strictly by token (optionally requiring matching frame_id; never kills other tabs)."""
        if not bridge_token:
            return False
        with self._lock:
            sess = self._sessions.get(bridge_token)
            if sess is None or (frame_id and sess.frame_id != frame_id):
                return False
            self._sessions.pop(bridge_token, None)
            return True

    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def authorize_call(
        self,
        *,
        bridge_token: str,
        frame_id: str,
        widget_uri: str,
        tool_name: str,
        arguments: dict[str, Any],
        scope: str,
        pack: ExpertPack,
        scopes: ScopeRegistry,
    ) -> AppBridgeSession:
        now = time.monotonic()
        with self._lock:
            sess = self._sessions.get(bridge_token)
            if sess is None:
                raise PermissionError("AppBridge session missing or revoked")
            if (now - sess.created_at) > self._abs_ttl_s or (
                now - sess.last_used_at
            ) > self._idle_ttl_s:
                self._sessions.pop(bridge_token, None)
                raise PermissionError("AppBridge session expired")
        if sess.frame_id != frame_id or sess.widget_uri != widget_uri:
            raise PermissionError("AppBridge session frame/widget binding mismatch")
        if sess.composed_sha256 != pack.pack_sha256:
            raise PermissionError("AppBridge session invalidated by pack manifest change")
        if sess.bound_scope and scope != sess.bound_scope:
            raise PermissionError(
                f"AppBridge session bound to scope {sess.bound_scope!r}, got {scope!r}"
            )
        if tool_name not in sess.allowed_tools or pack.policy.rules.get(tool_name) != "allow":
            raise PermissionError(f"Tool {tool_name!r} is not permitted for widget {widget_uri!r}")
        spec = pack.tools.get(tool_name)
        if spec is None:
            raise PermissionError(f"Tool {tool_name!r} is not declared in active pack")
        validate_tool_payload(spec.input_schema, arguments)
        scopes.validate_call(tool_name, arguments, scope)
        with self._lock:
            if bridge_token not in self._sessions:
                raise PermissionError("AppBridge session revoked during authorization")
            sess.last_used_at = now
            self._sessions.move_to_end(bridge_token)
        return sess
