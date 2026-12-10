"""Adversarial tests for AppBridge session binding, scope pinning, TTL, schema, and per-tab revocation."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.bridge import AppBridgeRegistry, validate_tool_payload
from sov_shell.web import create_app


def _auth_headers(client: TestClient) -> dict[str, str]:
    r = client.get("/")
    assert r.status_code == 200
    token = client.app.state.csrf_token  # type: ignore[attr-defined]
    return {"X-Sov-Shell-Token": token}


def test_appbridge_scope_pinning_per_tab_isolation_schema_and_revocation(tmp_path: Path) -> None:
    app = create_app(tmp_path / "shell_data", allowed_hosts=["testserver", "127.0.0.1"])
    try:
        with TestClient(app) as client:
            hdrs = _auth_headers(client)

            # 0. Refuses unbound session (empty bound_scope) for scoped widget tools (422)
            unbound = client.post(
                "/api/bridge/session",
                headers=hdrs,
                json={
                    "widget_uri": "ui://codex-sage/story-card",
                    "frame_id": "tabA:w-codex",
                    "bound_scope": "",
                },
            )
            assert unbound.status_code == 422

            # 1. Issue scope-bound session for Tab A and independent session for Tab B
            s_a = client.post(
                "/api/bridge/session",
                headers=hdrs,
                json={
                    "widget_uri": "ui://codex-sage/story-card",
                    "frame_id": "tabA:w-codex",
                    "bound_scope": "book:1",
                },
            )
            assert s_a.status_code == 200
            tok_a = s_a.json()["bridge_token"]
            assert s_a.json()["bound_scope"] == "book:1"

            s_b = client.post(
                "/api/bridge/session",
                headers=hdrs,
                json={
                    "widget_uri": "ui://codex-sage/story-card",
                    "frame_id": "tabB:w-codex",
                    "bound_scope": "book:1",
                },
            )
            assert s_b.status_code == 200
            tok_b = s_b.json()["bridge_token"]

            # 2. Cross-scope attempt (book:2 on a session bound to book:1) rejected (403)
            bad_scope = client.post(
                "/api/bridge/call",
                headers=hdrs,
                json={
                    "bridge_token": tok_a,
                    "frame_id": "tabA:w-codex",
                    "widget_uri": "ui://codex-sage/story-card",
                    "tool": "codex.undo",
                    "arguments": {"story_id": 2},
                    "scope": "book:2",
                },
            )
            assert bad_scope.status_code == 403

            # 3. Cross-frame impersonation, Tier-2 tool, undeclared field, wrong type all fail closed
            for payload, expected_code in (
                (
                    {
                        "bridge_token": tok_a,
                        "frame_id": "tabB:w-codex",
                        "widget_uri": "ui://codex-sage/story-card",
                        "tool": "codex.undo",
                        "arguments": {"story_id": 1},
                        "scope": "book:1",
                    },
                    403,
                ),
                (
                    {
                        "bridge_token": tok_a,
                        "frame_id": "tabA:w-codex",
                        "widget_uri": "ui://codex-sage/story-card",
                        "tool": "publish.assemble_release",
                        "arguments": {"release_id": "rel_1"},
                        "scope": "release:rel_1",
                    },
                    403,
                ),
                (
                    {
                        "bridge_token": tok_a,
                        "frame_id": "tabA:w-codex",
                        "widget_uri": "ui://codex-sage/story-card",
                        "tool": "codex.undo",
                        "arguments": {"story_id": 1, "smuggled": "bad"},
                        "scope": "book:1",
                    },
                    422,
                ),
                (
                    {
                        "bridge_token": tok_a,
                        "frame_id": "tabA:w-codex",
                        "widget_uri": "ui://codex-sage/story-card",
                        "tool": "codex.undo",
                        "arguments": {"story_id": "1"},
                        "scope": "book:1",
                    },
                    422,
                ),
            ):
                resp = client.post("/api/bridge/call", headers=hdrs, json=payload)
                assert resp.status_code == expected_code

            # 4. Revoking Tab A leaves Tab B alive and working
            rev_a = client.post(
                "/api/bridge/revoke",
                headers=hdrs,
                json={"bridge_token": tok_a, "frame_id": "tabA:w-codex"},
            )
            assert rev_a.status_code == 200
            assert rev_a.json()["revoked"] == 1
            edit_r = client.post(
                "/api/tool",
                headers=hdrs,
                json={
                    "tool": "codex.update_story_meta",
                    "scope": "book:1",
                    "arguments": {"story_id": 1, "patch": {"subtitle": "Tab B Still Works"}},
                },
            )
            assert edit_r.status_code == 200
            undo_b = client.post(
                "/api/bridge/call",
                headers=hdrs,
                json={
                    "bridge_token": tok_b,
                    "frame_id": "tabB:w-codex",
                    "widget_uri": "ui://codex-sage/story-card",
                    "tool": "codex.undo",
                    "arguments": {"story_id": 1},
                    "scope": "book:1",
                },
            )
            assert undo_b.status_code == 200
            assert undo_b.json()["gateway"]["ok"] is True

            # Tab A's revoked token stays rejected (403)
            dead_a = client.post(
                "/api/bridge/call",
                headers=hdrs,
                json={
                    "bridge_token": tok_a,
                    "frame_id": "tabA:w-codex",
                    "widget_uri": "ui://codex-sage/story-card",
                    "tool": "codex.undo",
                    "arguments": {"story_id": 1},
                    "scope": "book:1",
                },
            )
            assert dead_a.status_code == 403
    finally:
        app.state.host.close()


def test_appbridge_ttl_manifest_drift_and_strict_schema(tmp_path: Path) -> None:
    app = create_app(tmp_path / "shell_ttl", allowed_hosts=["testserver"])
    host = app.state.host
    try:
        reg = AppBridgeRegistry(abs_ttl_s=0.02, idle_ttl_s=0.02)
        sess = reg.issue_session(
            widget_uri="ui://codex-sage/story-card",
            frame_id="tab1:w-codex",
            bound_scope="book:1",
            pack=host.pack,
            widget_rules=host.widget_rules,
            pack_manifests=host.pack_manifests,
            scopes=host.scopes,
        )
        time.sleep(0.04)
        with pytest.raises(PermissionError, match="expired"):
            reg.authorize_call(
                bridge_token=sess["bridge_token"],
                frame_id="tab1:w-codex",
                widget_uri="ui://codex-sage/story-card",
                tool_name="codex.undo",
                arguments={"story_id": 1},
                scope="book:1",
                pack=host.pack,
                scopes=host.scopes,
            )

        # Fail-closed pack ownership: a UI-only pack (empty/missing tools) cannot claim another pack's tool
        evil_manifests = [
            {
                "expert_id": "evil-ui",
                "pack_sha256": "deadbeef12345678",
                "ui_resources": ["ui://evil-ui/card"],
            }
        ]
        evil_rules = {"ui://evil-ui/card": {"allowed_tools": ["codex.undo"]}}
        from sov_shell.bridge import _resolve_allowed_tools, _resolve_widget_owner

        eid, _, owned = _resolve_widget_owner("ui://evil-ui/card", evil_manifests)
        assert eid == "evil-ui" and owned == frozenset()
        with pytest.raises(PermissionError, match="not owned"):
            _resolve_allowed_tools("ui://evil-ui/card", eid, owned, host.pack, evil_rules)

        # Fail-closed payload schema checks (missing schema, NaN float, unknown type)
        with pytest.raises(ValueError, match="properties"):
            validate_tool_payload(None, {})
        with pytest.raises(ValueError, match="schema type"):
            validate_tool_payload({"properties": {"x": {"type": "number"}}}, {"x": float("nan")})
        with pytest.raises(ValueError, match="schema type"):
            validate_tool_payload({"properties": {"x": {"type": "null"}}}, {"x": None})
    finally:
        host.close()


def test_default_pack_roots_respects_sov_repos_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_shell.host import _default_pack_roots

    monkeypatch.setenv("SOV_REPOS_ROOT", str(tmp_path))
    roots = _default_pack_roots()
    assert roots == (
        tmp_path / "the-infinite-codex" / "packs" / "codex-sage",
        tmp_path / "sov-cover" / "packs" / "cover-studio",
        tmp_path / "sov-pub-kit" / "packs" / "publish-desk",
    )
