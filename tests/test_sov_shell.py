"""Real-boundary end-to-end tests for SOV Mega-App Shell (host, CLI, web, sandbox, CSRF, Approvals)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.cli import run_cli
from sov_shell.host import MegaAppHost
from sov_shell.web import create_app


def test_mega_app_shell_cli_approvals_idempotency_and_scope_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    host = MegaAppHost(tmp_path / "cli_data")
    try:
        st = run_cli(["status"], host=host)
        assert st["composed_expert_id"] == "codex-sage+cover-studio+publish-desk"
        assert len(st["ui_resources"]) == 3

        # Scope-vs-args mismatch, cross-family scope, empty-scope mutation & ACP proxy MUST fail closed!
        sid = st["default_story_id"]
        with pytest.raises(ValueError):
            host.call_tool("codex.export_book_brief", {"story_id": sid}, scope="book:999")
        with pytest.raises(ValueError):
            host.call_tool(
                "cover.update_layout",
                {"project_id": "cov_0123456789", "patch": {}},
                scope=f"book:{sid}",
            )
        with pytest.raises(ValueError):
            host.call_tool("publish.stage_release", {"release_id": "rel_x"}, scope="")
        acp_sid = host.session_for(f"book:{sid}", lane="qwen-aule-local")
        denied_acp = host.scoped_gateway.call_tool(
            "cover.update_layout",
            {"project_id": "cov_0123456789", "patch": {}},
            session_id=acp_sid,
            lane="qwen-aule-local",
        )
        assert denied_acp["ok"] is False and denied_acp["status"] == "DENIED_SCOPE"
        assert any(
            a["decision"] == "DENIED_SCOPE" and a["tool_name"] == "cover.update_layout"
            for a in host.state.tail_audit(limit=10)
        )
        with pytest.raises(ValueError, match="no scope binding"):
            host.call_tool("butler.unknown_tool", {}, scope=f"book:{sid}")
        # JSON-RPC proxy: reject cross-scope tamper (-32602), non-dict batch (-32600), bad JSON (-32700),
        # and allow same-scope tools/call cleanly!
        tamper_raw = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "cover.update_layout",
                        "arguments": {"project_id": "cov_0123456789", "patch": {}},
                    },
                }
            ),
            session_id=acp_sid,
            lane="qwen-aule-local",
        )
        assert json.loads(tamper_raw or "{}")["error"]["code"] == -32602
        batch_raw = host.scoped_gateway.handle_mcp_request(
            "[]", session_id=acp_sid, lane="qwen-aule-local"
        )
        assert json.loads(batch_raw or "{}")["error"]["code"] == -32600
        bad_json_raw = host.scoped_gateway.handle_mcp_request(
            "{not-json", session_id=acp_sid, lane="qwen-aule-local"
        )
        assert json.loads(bad_json_raw or "{}")["error"]["code"] == -32700
        ok_rpc_raw = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "codex.export_book_brief", "arguments": {"story_id": sid}},
                }
            ),
            session_id=acp_sid,
            lane="qwen-aule-local",
        )
        assert "error" not in json.loads(ok_rpc_raw or "{}")
        # Positive case: same-scope call succeeds through scoped_gateway!
        ok_acp = host.scoped_gateway.call_tool(
            "codex.export_book_brief", {"story_id": sid}, session_id=acp_sid, lane="qwen-aule-local"
        )
        assert ok_acp["ok"] is True
        with pytest.raises(ValueError):
            host.call_tool("cover.create_project", {"brief": {}}, scope="book:1")

        # CODEX -> Publishing -> Cover Studio -> Publishing Release Gate -> Tier-2 Approval via CLI!
        brief = run_cli(
            [
                "call",
                "codex.export_book_brief",
                "--scope",
                f"book:{sid}",
                "--args",
                f'{{"story_id": {sid}}}',
            ],
            host=host,
        )["result"]["brief"]
        chapters = run_cli(
            [
                "call",
                "codex.export_manuscript",
                "--scope",
                f"book:{sid}",
                "--args",
                f'{{"story_id": {sid}}}',
            ],
            host=host,
        )["result"]["chapters"]
        interior = host.call_tool(
            "publish.compile_interior", {"brief": brief, "chapters": chapters}, scope=f"book:{sid}"
        )
        updated_brief = interior["result"]["updated_brief"]

        c_res = host.call_tool(
            "cover.create_project",
            {"brief": updated_brief, "formats": ["kdp_ebook", "kdp_paperback", "kdp_hardcover"]},
            scope="cover:new",
        )
        assert c_res["ok"] is True and c_res["status"] == "ALLOWED_REVERSIBLE_WRITE"
        pid = c_res["result"]["project"]["project_id"]
        ren = host.call_tool("cover.render_package", {"project_id": pid}, scope=f"cover:{pid}")
        assert ren["ok"] is True
        cover_pkg = ren["result"]["package"]

        rid = "rel_cli_proof"
        staged = host.call_tool(
            "publish.stage_release",
            {
                "release_id": rid,
                "brief": updated_brief,
                "chapters": chapters,
                "cover_package": cover_pkg,
            },
            scope=f"release:{rid}",
        )
        assert staged["ok"] is True and staged["result"]["validation"]["passed"] is True
        stage_cs = staged["changeset_id"]

        req = host.call_tool(
            "publish.assemble_release",
            {"release_id": rid, "expected_changeset_id": stage_cs},
            scope=f"release:{rid}",
        )
        assert req["status"] == "REQUIRES_CONFIRMATION"
        ticket_id = str(req["ticket_id"])
        assert len(run_cli(["approvals"], host=host)["pending"]) == 1

        # First approve succeeds and assembles verified KDP Release ZIP; second approve MUST fail!
        approved = run_cli(["approve", ticket_id, "--by", "owner", "--note", "Ship it"], host=host)
        assert approved["execution"]["ok"] is True
        assert approved["execution"]["status"] == "ALLOWED_CONFIRMED"
        with zipfile.ZipFile(approved["execution"]["result"]["bundle_path"], "r") as zf:
            assert "release_manifest.json" in zf.namelist()
            assert "interior/book.epub" in zf.namelist()
            assert "cover/kdp_paperback_6x9.pdf" in zf.namelist()
        with pytest.raises(ValueError, match="already"):
            host.decide_confirmation(ticket_id, decision="approved")
    finally:
        host.close()


def test_mega_app_web_security_sandbox_csrf_and_file_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "web_data", allowed_hosts=["testserver"])
    client = TestClient(app)
    try:
        assert client.get("/health").json()["ok"] is True

        # Unauthenticated /api/* requests MUST fail 401 before session cookie is issued!
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/approvals").status_code == 401
        assert client.get("/api/ui/codex-sage/story-card").status_code == 401

        # GET / sets HttpOnly SameSite=Strict session cookie + X-Frame-Options: DENY + no-store!
        home = client.get("/")
        assert home.status_code == 200
        assert home.headers["x-frame-options"] == "DENY"
        assert home.headers["x-content-type-options"] == "nosniff"
        assert "no-store" in home.headers["cache-control"]
        assert 'sandbox="allow-scripts"' in home.text and "allow-same-origin" not in home.text
        csrf = app.state.csrf_token

        # Mutations WITHOUT X-Sov-Shell-Token MUST fail 403; valid token WITHOUT cookie MUST fail 401!
        assert client.post("/api/tool", json={"tool": "codex.list_stories"}).status_code == 403
        assert client.post("/api/prompt", json={"message": "export brief"}).status_code == 403
        assert (
            client.post("/api/approvals/cfm_fake", json={"decision": "approved"}).status_code == 403
        )
        no_cookie = TestClient(app)
        assert (
            no_cookie.post(
                "/api/tool",
                json={"tool": "codex.list_stories"},
                headers={"X-Sov-Shell-Token": csrf},
            ).status_code
            == 401
        )

        # Spoofed identity headers MUST NOT change server-assigned resolved_by='local-owner'!
        headers = {"X-Sov-Shell-Token": csrf}
        cov_c = client.post(
            "/api/tool",
            json={
                "tool": "cover.create_project",
                "scope": "cover:new",
                "arguments": {"brief": {"title": "T", "author": "A", "genre": "G"}},
            },
            headers=headers,
        ).json()
        pid = cov_c["gateway"]["result"]["project"]["project_id"]
        t2 = client.post(
            "/api/tool",
            json={
                "tool": "cover.generate_art_google",
                "scope": f"cover:{pid}",
                "arguments": {"project_id": pid, "prompt": "fog"},
            },
            headers=headers,
        ).json()
        tid = t2["gateway"]["ticket_id"]
        spoofed = client.post(
            f"/api/approvals/{tid}",
            json={"decision": "rejected", "note": "spoof check"},
            headers={
                **headers,
                "Tailscale-User-Login": "attacker@evil",
                "X-Tailscale-User-Login": "attacker@evil",
            },
        )
        assert spoofed.status_code == 200
        assert spoofed.json()["decision"]["ticket"]["resolved_by"] == "local-owner"
        # Disabled subscription lane MUST fail closed with 403 on BOTH /api/prompt AND /api/tool!
        res = client.post(
            "/api/prompt",
            json={"message": "export brief", "lane": "claude-opus-5-5"},
            headers=headers,
        )
        assert res.status_code == 403
        tool_dis = client.post(
            "/api/tool",
            json={"tool": "codex.list_stories", "lane": "claude-opus-5-5"},
            headers=headers,
        )
        assert tool_dis.status_code == 403
        local_res = client.post(
            "/api/prompt",
            json={"message": "export brief", "lane": "qwen-aule-local"},
            headers=headers,
        )
        assert local_res.status_code == 200
        assert local_res.json()["turn"]["lane"] == "qwen-aule-local"

        # All 3 sandboxed MCP Apps ui:// widgets serve with CSP: sandbox allow-scripts!
        for path in (
            "/api/ui/codex-sage/story-card",
            "/api/ui/cover-studio/preview",
            "/api/ui/publish-desk/release-card",
        ):
            w = client.get(path)
            assert w.status_code == 200
            assert "sandbox allow-scripts" in w.headers["content-security-policy"]

        # Traversal, dotfiles, and symlinks rejected cleanly!
        assert client.get("/api/cover-files/..%2Fetc/passwd").status_code in (400, 404)
        assert client.get("/api/cover-files/cov_1234567890/.hidden.jpg").status_code == 400
        sym_dir = app.state.host.cover_store.exports_dir / "cov_symtest"
        sym_dir.mkdir(parents=True, exist_ok=True)
        (sym_dir / "leak.pdf").symlink_to("/etc/hostname")
        assert client.get("/api/cover-files/cov_symtest/leak.pdf").status_code == 404
    finally:
        app.state.host.close()
