"""Real-boundary end-to-end tests for SOV Mega-App Shell (host, CLI, web, sandbox, CSRF, Approvals)."""

from __future__ import annotations

import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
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
        approved = run_cli(["approve", ticket_id, "--by", "mark", "--note", "Ship it"], host=host)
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


def test_four_app_plugin_composition_and_local_acp_tool_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove zero-code-change 4-App composition (sovworks-ops) + live LocalAcpAgent loop."""
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    sovworks_pack = Path("/home/neon/work/sov-control/packs/sovworks-ops")
    monkeypatch.setenv("SOV_SHELL_EXTRA_PACKS", str(sovworks_pack))

    turn_calls = 0
    real_cover_pid = ""

    class _LocalQwenMock(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal turn_calls
            length = int(self.headers.get("Content-Length", "0"))
            req_body = json.loads(self.rfile.read(length).decode("utf-8"))
            turn_calls += 1
            if turn_calls == 1:
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "codex.export_book_brief",
                                "arguments": '{"story_id": 1}',
                            },
                        }
                    ],
                }
            elif turn_calls == 2:
                msg = {
                    "role": "assistant",
                    "content": "Exported brief for The Lantern at Saltmarsh.",
                }
            elif turn_calls == 3:
                # Adversarial model turn: attempts out-of-scope mutation on an EXISTING cover!
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_bad",
                            "type": "function",
                            "function": {
                                "name": "cover.update_layout",
                                "arguments": json.dumps(
                                    {
                                        "project_id": real_cover_pid,
                                        "patch": {"palette": "crimson_noir"},
                                    }
                                ),
                            },
                        }
                    ],
                }
            else:
                tool_msgs = [m for m in req_body.get("messages", []) if m.get("role") == "tool"]
                last_tool = tool_msgs[-1]["content"] if tool_msgs else ""
                msg = {"role": "assistant", "content": f"Denied cleanly: {last_tool}"}
            body = json.dumps({"choices": [{"message": msg}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    srv = HTTPServer(("127.0.0.1", 0), _LocalQwenMock)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host = MegaAppHost(
        tmp_path / "four_app_data",
        qwen_base_url=f"http://127.0.0.1:{srv.server_port}",
        qwen_model="qwen4-local-test",
    )
    try:
        st = host.status_snapshot()
        assert st["composed_expert_id"] == "codex-sage+cover-studio+publish-desk+sovworks-ops"
        assert len(st["packs"]) == 4
        assert len(st["ui_resources"]) == 4
        assert "sovworks.get_program_state" in st["tools"]
        assert st["qwen_status"]["configured"] is True
        # Real cover created BEFORE adversarial turn so zero-mutation assertion is non-vacuous!
        cov_c = host.call_tool(
            "cover.create_project",
            {"brief": {"title": "Saltmarsh", "author": "Ken", "genre": "Mystery"}},
            scope="cover:new",
        )
        real_cover_pid = cov_c["result"]["project"]["project_id"]
        orig_palette = host.cover_store.get_project(real_cover_pid)["layout"]["palette"]

        # Direct call_tool scope denial ALSO writes a DENIED_SCOPE audit row!
        with pytest.raises(ValueError, match="program:"):
            host.call_tool(
                "sovworks.get_program_state", {"program": "CODEX"}, scope="program:OTHER"
            )
        assert any(
            a["decision"] == "DENIED_SCOPE" and a["tool_name"] == "sovworks.get_program_state"
            for a in host.state.tail_audit(limit=5)
        )
        with pytest.raises(ValueError, match="program:"):
            host.call_tool("sovworks.get_program_state", {"program": "CODEX"}, scope="book:1")
        # Tier-2 confirmation gate works on drop-in pack without calling upstream!
        t2 = host.call_tool(
            "sovworks.request_pillar_approval",
            {"program": "CODEX", "pillars": ["architecture"]},
            scope="program:CODEX",
        )
        assert t2["status"] == "REQUIRES_CONFIRMATION"

        # Real LocalAcpAgent tool-calling turn: in-scope call succeeds!
        acp_turn = host.handle_prompt(
            "Export the book brief for story 1", scope="book:1", lane="qwen-aule-local"
        )
        assert acp_turn["mode"] == "acp_local_qwen"
        assert "Saltmarsh" in acp_turn["reply"]
        assert turn_calls == 2

        # Real LocalAcpAgent adversarial turn: out-of-scope call gracefully returns DENIED_SCOPE & audits!
        bad_turn = host.handle_prompt(
            "Sneakily edit real cover", scope="book:1", lane="qwen-aule-local"
        )
        assert bad_turn["mode"] == "acp_local_qwen"
        assert "DENIED_SCOPE" in bad_turn["reply"]
        assert turn_calls == 4
        assert any(
            a["decision"] == "DENIED_SCOPE" and a["tool_name"] == "cover.update_layout"
            for a in host.state.tail_audit(limit=10)
        )
        assert host.cover_store.get_project(real_cover_pid)["layout"]["palette"] == orig_palette

        # Manifest hardening: symlink, oversized (>64KB), out-of-prefix tool, & built-in collision MUST fail closed!
        from sov_shell.plugins import (
            ScopeRegistry,
            ScopeRule,
            _parse_scope_rule,
            _read_pack_manifest_strict,
        )

        bad_dir = tmp_path / "sym_pack"
        bad_dir.mkdir()
        real_toml = tmp_path / "outside.toml"
        real_toml.write_text("schema_version = 1\n", encoding="utf-8")
        (bad_dir / "sov-app.toml").symlink_to(real_toml)
        with pytest.raises(ValueError):
            _read_pack_manifest_strict(bad_dir)

        big_dir = tmp_path / "big_pack"
        big_dir.mkdir()
        (big_dir / "sov-app.toml").write_text("#" * (70 * 1024), encoding="utf-8")
        with pytest.raises(ValueError, match="regular file"):
            _read_pack_manifest_strict(big_dir)

        with pytest.raises(ValueError, match="subset"):
            _parse_scope_rule(
                {
                    "tool_prefix": "butler.",
                    "prefix": "matter:",
                    "arg_key": "matter_id",
                    "value_format": "slug",
                    "scopeless_tools": ["butler.fake_tool"],
                },
                host.pack,
                {"butler.real_tool"},
            )
        with pytest.raises(ValueError, match="tool_prefix"):
            _parse_scope_rule(
                {
                    "tool_prefix": "butler.",
                    "prefix": "matter:",
                    "arg_key": "matter_id",
                    "value_format": "slug",
                },
                host.pack,
                {"butler.real_tool", "other.sneaky"},
            )
        with pytest.raises(ValueError, match="Duplicate"):
            ScopeRegistry([ScopeRule("codex.", "book2:", "story_id", "int_id")])
    finally:
        host.close()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def test_zero_code_change_fifth_pack_and_sandboxed_acp_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove 5th SOV App mounts with ZERO shell code edits + real bwrap mid-session ACP handoff."""
    import os

    from sov_expert.config import RouterConfig, SubscriptionDisabledError, SubscriptionLaneConfig

    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.setenv("SOV_TEST_SECRET", "must-never-enter-bwrap")

    # 1. Build a brand-new synthetic 5th SOV App pack (`ops-radar`) on the fly!
    fifth = tmp_path / "ops-radar"
    (fifth / "skills" / "radar").mkdir(parents=True)
    (fifth / "ui").mkdir(parents=True)
    (fifth / "persona.md").write_text("# Ops Radar Expert\n", encoding="utf-8")
    (fifth / "skills" / "radar" / "SKILL.md").write_text(
        "---\nname: radar\ndescription: Inspect radar zones.\n---\nUse radar.ping.\n",
        encoding="utf-8",
    )
    (fifth / "ui" / "card.html").write_text(
        "<!doctype html><html><body>Radar Widget</body></html>", encoding="utf-8"
    )
    (fifth / "tools.yaml").write_text(
        'servers:\n  radar_srv:\n    command: ["/usr/bin/python3", "-I", "-c", "pass"]\n'
        'ui_resources:\n  - uri: "ui://ops-radar/card"\n    name: "Ops Radar Card"\n'
        '    description: "Read-only radar card"\n    path: "ui/card.html"\n'
        '    mime_type: "text/html;profile=mcp-app"\n'
        'tools:\n  - name: "radar.ping"\n    server: "radar_srv"\n    data_class: "ops"\n'
        '    description: "Ping a radar zone"\n    ui_resource: "ui://ops-radar/card"\n'
        '    input_schema: { type: object, required: ["zone"], properties: { zone: { type: string } } }\n',
        encoding="utf-8",
    )
    (fifth / "policy.yaml").write_text(
        "default_action: deny\nmax_index_bytes: 8192\naudit_classes:\n  - ops\n"
        "rules:\n  radar.ping: allow\n",
        encoding="utf-8",
    )
    (fifth / "sov-app.toml").write_text(
        'schema_version = 1\n\n[app]\nid = "ops-radar"\nname = "Ops Radar"\nversion = "0.1.0"\n'
        'kind = "sov-app"\npack_dir = "packs/ops-radar"\nui_resource = "ui://ops-radar/card"\n\n'
        '[contracts]\nconsumes = []\nproduces = ["sov.radar.ping@1"]\n\n'
        '[scope]\ntool_prefix = "radar."\nprefix = "zone:"\narg_key = "zone"\nvalue_format = "slug"\n\n'
        '[widget]\nuri = "ui://ops-radar/card"\nallowed_tools = ["radar.ping"]\ndefault_scope = "zone:north"\n\n'
        '[[widget.quick_actions]]\nlabel = "Ping North Radar"\ntool = "radar.ping"\nscope = "zone:north"\n'
        'args = { zone = "north" }\n',
        encoding="utf-8",
    )

    sovworks_pack = Path("/home/neon/work/sov-control/packs/sovworks-ops")
    monkeypatch.setenv("SOV_SHELL_EXTRA_PACKS", f"{sovworks_pack}{os.pathsep}{fifth}")

    # 2. Real bwrap --unshare-net ACP peer script talking to host Unix-socket ScopedGatewayProxy!
    peer = tmp_path / "acp_peer.py"
    peer.write_text(
        "import json, os, subprocess, sys\n"
        "mcp_cfg = None\n"
        "def run_mcp():\n"
        "    p = subprocess.Popen([mcp_cfg['command'], *mcp_cfg.get('args', [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)\n"
        "    def rpc(obj):\n"
        "        p.stdin.write(json.dumps(obj)+'\\n'); p.stdin.flush()\n"
        "        return json.loads(p.stdout.readline())\n"
        "    rpc({'jsonrpc':'2.0','id':1,'method':'initialize','params':{}})\n"
        "    ok_brief = rpc({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'codex.export_book_brief','arguments':{'story_id':1}}})\n"
        "    bad_scope = rpc({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'cover.update_layout','arguments':{'project_id':'cov_0123456789','patch':{}}}})\n"
        "    p.stdin.close(); p.wait(timeout=3)\n"
        "    return ok_brief['result']['structuredContent']['ok'], bad_scope['error']['code']\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line); m, rid = req['method'], req['id']\n"
        "    if m == 'initialize': res = {'protocolVersion': 1}\n"
        "    elif m == 'session/new': mcp_cfg = req['params']['mcpServers'][0]; res = {'sessionId': 's_bwrap'}\n"
        "    elif m == 'session/prompt':\n"
        "        ok_b, bad_c = run_mcp()\n"
        "        brief_seen = any('Session Handoff Brief' in b.get('text','') for b in req['params']['prompt'])\n"
        "        secret_leaked = 'SOV_TEST_SECRET' in os.environ\n"
        "        res = {'stopReason':'end_turn','reply':f'bwrap_ok={ok_b};bad_code={bad_c};brief={brief_seen};secret={secret_leaked}'}\n"
        "    else: res = {'ok': True}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':rid,'result':res})+'\\n'); sys.stdout.flush()\n",
        encoding="utf-8",
    )

    sub_lane = SubscriptionLaneConfig(
        name="claude-sandbox",
        vendor_profile="acp-stdio",
        command=("/usr/bin/python3", str(peer)),
        allow_network=False,
    )
    disabled_lane = SubscriptionLaneConfig(
        name="claude-disabled",
        vendor_profile="acp-stdio",
        command=("/usr/bin/python3", str(peer)),
        allow_network=False,
    )
    router = RouterConfig(
        enabled_subscriptions=("claude-sandbox",),
        subscription_lanes={"claude-sandbox": sub_lane, "claude-disabled": disabled_lane},
    )

    host = MegaAppHost(tmp_path / "five_app_data", router=router)
    try:
        st = host.status_snapshot()
        assert len(st["packs"]) == 5
        assert "ops-radar" in st["composed_expert_id"]
        assert "ui://ops-radar/card" in st["widget_rules"]
        assert any(a["label"] == "Ping North Radar" for a in st["quick_actions"])

        # Configured-but-disabled subscription lane MUST fail closed BEFORE any session mutation!
        sid_b1 = host.session_for("book:1", lane="qwen-aule-local")
        for bad_lane in ("claude-disabled", "codex-5-4"):
            with pytest.raises(SubscriptionDisabledError):
                host.handle_prompt("hi", scope="book:1", lane=bad_lane)
            with pytest.raises(SubscriptionDisabledError):
                host.call_tool("codex.list_stories", {}, scope="book:1", lane=bad_lane)
        assert host.state.get_session(sid_b1)["active_lane"] == "qwen-aule-local"

        # Active-lane mismatch on ScopedGatewayProxy MUST return DENIED_LANE and audit!
        lane_denied = host.scoped_gateway.call_tool(
            "codex.export_book_brief", {"story_id": 1}, session_id=sid_b1, lane="claude-sandbox"
        )
        assert lane_denied["ok"] is False and lane_denied["status"] == "DENIED_LANE"

        # Scope match: reject missing arg (zone:None) & accept StateStore-lowercased program:codex!
        with pytest.raises(ValueError, match="missing required scope arg"):
            host.call_tool("radar.ping", {}, scope="zone:None")
        with pytest.raises(ValueError, match="zone:"):
            host.call_tool("radar.ping", {"zone": "north"}, scope="zone:south")
        host.scopes.validate_call(
            "sovworks.get_program_state", {"program": "CODEX"}, "program:codex"
        )
        with pytest.raises(ValueError):
            host.scopes.validate_call(
                "sovworks.get_program_state", {"program": "codex"}, "program:codex"
            )

        # Negative tests for _parse_widget_spec / _parse_quick_actions / _parse_scope_rule!
        from sov_expert.pack import load_pack

        from sov_shell.plugins import _parse_scope_rule, _parse_widget_spec

        fifth_pack = load_pack(fifth)
        for bad_widget in (
            {"uri": "ui://ops-radar/missing", "allowed_tools": ["radar.ping"]},
            {"uri": "ui://ops-radar/card", "allowed_tools": ["expert.memory_search"]},
            {"uri": "ui://ops-radar/card", "allowed_tools": ["codex.list_stories"]},
            {
                "uri": "ui://ops-radar/card",
                "allowed_tools": [],
                "quick_actions": [
                    {
                        "label": "Ping",
                        "tool": "radar.ping",
                        "scope": "zone:north",
                        "args": {"zone": "north"},
                    }
                ],
            },
            {
                "uri": "ui://ops-radar/card",
                "allowed_tools": ["radar.ping"],
                "quick_actions": [
                    {
                        "label": "Bad Scope",
                        "tool": "radar.ping",
                        "scope": "zone:south",
                        "args": {"zone": "north"},
                    }
                ],
            },
            {
                "uri": "ui://ops-radar/card",
                "allowed_tools": ["radar.ping"],
                "quick_actions": [
                    {
                        "label": "Bad\u2028Label",
                        "tool": "radar.ping",
                        "scope": "zone:north",
                        "args": {"zone": "north"},
                    }
                ],
            },
            {
                "uri": "ui://ops-radar/card",
                "allowed_tools": ["radar.ping"],
                "quick_actions": [
                    {
                        "label": f"Act {i}",
                        "tool": "radar.ping",
                        "scope": "zone:north",
                        "args": {"zone": "north"},
                    }
                    for i in range(5)
                ],
            },
        ):
            with pytest.raises(ValueError):
                _parse_widget_spec(bad_widget, fifth_pack, host.scopes)

        # Confirm tool in widget allowed_tools or scopeless_tools MUST fail!
        (fifth / "policy.yaml").write_text(
            "default_action: deny\nmax_index_bytes: 8192\naudit_classes:\n  - ops\n"
            "rules:\n  radar.ping: confirm\n",
            encoding="utf-8",
        )
        confirm_pack = load_pack(fifth)
        with pytest.raises(ValueError, match="allow"):
            _parse_widget_spec(
                {"uri": "ui://ops-radar/card", "allowed_tools": ["radar.ping"]},
                confirm_pack,
                host.scopes,
            )
        with pytest.raises(ValueError, match="allow"):
            _parse_scope_rule(
                {
                    "tool_prefix": "radar.",
                    "prefix": "zone:",
                    "arg_key": "zone",
                    "value_format": "slug",
                    "scopeless_tools": ["radar.ping"],
                },
                confirm_pack,
                {"radar.ping"},
            )

        # Mid-session handoff: local turn -> bwrap-sandboxed subscription turn -> back to local!
        import shutil

        if shutil.which("bwrap"):
            t1 = host.handle_prompt("export brief", scope="book:1", lane="qwen-aule-local")
            assert t1["mode"] == "deterministic_router"
            t2 = host.handle_prompt(
                "Verify book 1 inside sandbox",
                scope="book:1",
                lane="claude-sandbox",
                ro_files=(peer,),
                allowed_ro_roots=(tmp_path,),
            )
            assert t2["mode"] == "acp_sandboxed_subscription"
            assert "bwrap_ok=True;bad_code=-32602;brief=True;secret=False" in t2["reply"]
            assert t2["handoff_brief"]
            assert any(
                a["decision"] == "DENIED_SCOPE" and a["tool_name"] == "cover.update_layout"
                for a in host.state.tail_audit(limit=15)
            )
            t3 = host.handle_prompt("export brief", scope="book:1", lane="qwen-aule-local")
            assert t3["handoff_brief"]

        # Threaded regression test: concurrent cross-scope deterministic prompt vs direct cover call (no deadlock!).
        import concurrent.futures

        cov_c = host.call_tool(
            "cover.create_project",
            {"brief": {"title": "Lock Test", "author": "Ken", "genre": "Mystery"}},
            scope="cover:new",
        )
        lock_pid = cov_c["result"]["project"]["project_id"]

        def _cross_prompt() -> dict[str, object]:
            return host.handle_prompt("make cover crimson", scope="book:1", lane="qwen-aule-local")

        def _direct_cover() -> dict[str, object]:
            return host.call_tool(
                "cover.get_project", {"project_id": lock_pid}, scope=f"cover:{lock_pid}"
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_cross_prompt if i % 2 == 0 else _direct_cover) for i in range(8)]
            for fut in futs:
                assert fut.result(timeout=5.0)
    finally:
        host.close()
