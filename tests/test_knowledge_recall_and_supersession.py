"""Vertical Slice 4 tests: built-in expert.* scope isolation, shared recall, and explicit supersession."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sov_shell.coach import work_revision
from sov_shell.host import MegaAppHost
from sov_shell.web import create_app


def test_builtin_expert_tools_unblocked_and_strictly_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    host = MegaAppHost(data_dir=tmp_path / "expert_scope_data")
    try:
        # Valid work:* and book:* scopes allow all 4 built-in expert.* tools.
        sid_a = host.session_for("work:book_a", lane="qwen-aule-local")
        sid_b = host.session_for("work:book_b", lane="qwen-aule-local")
        sid_book = host.session_for("book:42", lane="qwen-aule-local")

        r_skill = host.scoped_gateway.call_tool(
            "expert.load_skill",
            {"name": "codex-sage/story-craft"},
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_skill["ok"] is True and "body" in (r_skill.get("result") or {})

        r_add = host.scoped_gateway.call_tool(
            "expert.memory_add",
            {
                "key": "mara_trait",
                "content": "Mara cannot read; she recognizes the wax seal by touch.",
                "tags": "mara,canon",
            },
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_add["ok"] is True

        r_search_a = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara wax seal"},
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_search_a["ok"] is True
        items_a = (r_search_a.get("result") or {}).get("items") or []
        assert any("cannot read" in str(it.get("content") or "") for it in items_a)

        # Cross-work isolation: Book B cannot read Book A's memory.
        r_search_b = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara wax seal"},
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert r_search_b["ok"] is True
        assert ((r_search_b.get("result") or {}).get("items") or []) == []

        r_hist = host.scoped_gateway.call_tool(
            "expert.session_history", {"limit": 5}, session_id=sid_a, lane="qwen-aule-local"
        )
        assert r_hist["ok"] is True

        # book:* scope works identically, including through JSON-RPC MCP tools/call.
        mcp_ok = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "expert.memory_add",
                        "arguments": {"key": "book42_note", "content": "Book 42 pacing note"},
                    },
                }
            ),
            session_id=sid_book,
            lane="qwen-aule-local",
        )
        assert mcp_ok is not None
        mcp_ok_obj = json.loads(mcp_ok)
        assert "error" not in mcp_ok_obj and "result" in mcp_ok_obj

        # Vault world:<world_hex> scopes also work for expert.* tools and stay isolated per world.
        sid_w1 = host.session_for("world:world_4f1acf0c", lane="qwen-aule-local")
        sid_w2 = host.session_for("world:world_9999aaaa", lane="qwen-aule-local")
        r_w_add = host.scoped_gateway.call_tool(
            "expert.memory_add",
            {"key": "world_lore", "content": "Iron bells ring twice before fogfall."},
            session_id=sid_w1,
            lane="qwen-aule-local",
        )
        assert r_w_add["ok"] is True
        r_w_search = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Iron bells fogfall"},
            session_id=sid_w1,
            lane="qwen-aule-local",
        )
        assert r_w_search["ok"] is True and any(
            "Iron bells" in str(it.get("content") or "")
            for it in ((r_w_search.get("result") or {}).get("items") or [])
        )
        r_w_other = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Iron bells fogfall"},
            session_id=sid_w2,
            lane="qwen-aule-local",
        )
        assert (
            r_w_other["ok"] is True and ((r_w_other.get("result") or {}).get("items") or []) == []
        )

        # Fail-closed checks: empty scope, cover:new, and mismatched explicit scope arg are DENIED_SCOPE.
        sid_empty = host.session_for("", lane="qwen-aule-local")
        for tool_name, args in (
            ("expert.load_skill", {"name": "codex-sage/story-craft"}),
            ("expert.memory_add", {"key": "k", "content": "v"}),
            ("expert.memory_search", {"query": "Mara"}),
            ("expert.session_history", {"limit": 5}),
        ):
            denied = host.scoped_gateway.call_tool(
                tool_name, args, session_id=sid_empty, lane="qwen-aule-local"
            )
            assert denied["ok"] is False and denied["status"] == "DENIED_SCOPE"

        sid_new = host.session_for("cover:new", lane="qwen-aule-local")
        denied_new = host.scoped_gateway.call_tool(
            "expert.memory_search", {"query": "Mara"}, session_id=sid_new, lane="qwen-aule-local"
        )
        assert denied_new["ok"] is False and denied_new["status"] == "DENIED_SCOPE"

        denied_mismatch = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara", "scope": "work:book_a"},
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert denied_mismatch["ok"] is False and denied_mismatch["status"] == "DENIED_SCOPE"

        mcp_denied = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "expert.memory_search",
                        "arguments": {"query": "Mara", "scope": "work:book_a"},
                    },
                }
            ),
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert mcp_denied is not None
        assert json.loads(mcp_denied)["error"]["code"] == -32602
    finally:
        host.close()


def _setup_coach_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured: list[str]) -> None:
    tok = tmp_path / "coach_token"
    tok.write_text("dummy-test-token", encoding="utf-8")
    monkeypatch.setenv("SOV_COACH_AGENT_URL", "http://127.0.0.1:18999")
    monkeypatch.setenv("SOV_COACH_AGENT_TOKEN_FILE", str(tok))

    def _fake_http_json(
        url: str, token: str, *, payload: dict[str, Any] | None = None, timeout: int = 65
    ) -> dict[str, Any]:
        if payload and "prompt" in payload:
            captured.append(str(payload["prompt"]))
        return {
            "id": "call_test_1",
            "state": "succeeded",
            "result": {"text": "Acknowledged.", "model": "gpt-6.3-astra"},
        }

    monkeypatch.setattr("sov_shell.coach._http_json", _fake_http_json)


def test_astra_11_step_cross_model_mara_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra's exact 11-step cross-model acceptance test over real SQLite + intercepted model calls."""
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    data_dir = tmp_path / "mara_vault_data"
    captured_prompts: list[str] = []
    _setup_coach_stub(tmp_path, monkeypatch, captured_prompts)

    # --- Steps 1-2: Build 20-scene novel, record Mara + 1910/1932 anachronism + scoped memory ---
    app1 = create_app(data_dir=data_dir, allowed_hosts=["testserver"])
    try:
        c1 = TestClient(app1, base_url="http://testserver")
        assert c1.get("/").status_code == 200
        h1 = {"X-Sov-Shell-Token": app1.state.csrf_token}

        w_a = c1.post("/api/vault/works", json={"title": "The Wax Seal"}, headers=h1).json()[
            "bundle"
        ]["work"]
        book_a, world_a = str(w_a["id"]), str(w_a["world_id"])

        # Approve Story Coach proposal adding Mara's illiteracy trait.
        apply_mara = c1.post(
            f"/api/vault/works/{book_a}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "character_sheet",
                        "title": "Add Mara",
                        "payload": {
                            "name": "Mara",
                            "summary": "Mara cannot read. She recognizes the seal by touch.",
                        },
                    }
                ]
            },
            headers=h1,
        )
        assert apply_mara.status_code == 200 and apply_mara.json()["ok"] is True

        # Add historical fact (1932 train) + a rejected ending decision guardrail.
        assert (
            c1.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "real_fact",
                    "entry_type": "fact",
                    "name": "Silver Comet",
                    "timeline_date": "1932",
                    "summary": "Streamlined express train that entered service in 1932.",
                },
                headers=h1,
            ).status_code
            == 200
        )
        assert (
            c1.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "decision",
                    "name": "Twins Ending",
                    "status": "rejected",
                    "summary": "Rejected because the secret-twin twist felt too predictable.",
                },
                headers=h1,
            ).status_code
            == 200
        )

        # Populate 20 scenes so Scene 19 sits far past the old 12-beat cutoff.
        for idx in range(1, 21):
            payload: dict[str, Any] = {
                "title": f"Scene {idx}: {'The Depot Packet' if idx == 19 else f'Beat {idx}'}",
                "beat_goal": (
                    "Mara intercepts the courier packet at the depot"
                    if idx == 19
                    else f"Advance plot step {idx}"
                ),
                "prose": (
                    "Under the 1910 station gaslamps, Mara boarded the Silver Comet and felt the broken wax crest."
                    if idx == 19
                    else f"Draft prose for beat {idx}."
                ),
                "timeline_date": "1910" if idx == 19 else "1909",
                "swain": (
                    {
                        "goal": "Intercept the dispatch before midnight",
                        "conflict": "Station guards check tickets",
                        "disaster": "She cannot decipher the ciphered letter",
                    }
                    if idx == 19
                    else {}
                ),
            }
            assert (
                c1.post(f"/api/vault/works/{book_a}/sections", json=payload, headers=h1).status_code
                == 200
            )

        # Store both work-scoped AND world-scoped expert memories via the unblocked expert.memory_add tool.
        sid_a = app1.state.host.session_for(f"work:{book_a}", lane="qwen-aule-local")
        mem_res = app1.state.host.scoped_gateway.call_tool(
            "expert.memory_add",
            {
                "key": "mara_act3_reveal",
                "content": "Reserve Mara's illiteracy reveal for the Act III midpoint.",
                "tags": "mara,pacing",
            },
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert mem_res["ok"] is True
        sid_wa = app1.state.host.session_for(f"world:{world_a}", lane="qwen-aule-local")
        wmem_res = app1.state.host.scoped_gateway.call_tool(
            "expert.memory_add",
            {
                "key": "wax_seal_custom",
                "content": "Imperial wax seals use crimson tallow pressed with a laurel stamp.",
                "tags": "world,seal",
            },
            session_id=sid_wa,
            lane="qwen-aule-local",
        )
        assert wmem_res["ok"] is True
    finally:
        app1.state.host.close()

    # --- Steps 3-6: Close & reopen DB cleanly under a second model lane (story-coach-pro) ---
    app2 = create_app(data_dir=data_dir, allowed_hosts=["testserver"])
    try:
        c2 = TestClient(app2, base_url="http://testserver")
        assert c2.get("/").status_code == 200
        h2 = {"X-Sov-Shell-Token": app2.state.csrf_token}

        r_mara = c2.post(
            "/api/vault/intent",
            json={
                "prompt": "What must we remember about Mara in scene 19?",
                "active_work_id": book_a,
                "lane": "story-coach-pro",
            },
            headers=h2,
        )
        assert r_mara.status_code == 200 and r_mara.json()["ok"] is True
        prompt_mara = captured_prompts[-1]
        assert "Mara cannot read. She recognizes the seal by touch." in prompt_mara
        assert "Mara intercepts the courier packet at the depot" in prompt_mara
        assert "She cannot decipher the ciphered letter" in prompt_mara
        assert "felt the broken wax crest" in prompt_mara
        assert "Reserve Mara's illiteracy reveal for the Act III midpoint." in prompt_mara
        assert "Imperial wax seals use crimson tallow" in prompt_mara
        assert "Silver Comet" in prompt_mara and "1910" in prompt_mara and "1932" in prompt_mara
        assert "DECIDED AGAINST" in prompt_mara and "Twins Ending" in prompt_mara

        r_hist = c2.post(
            "/api/vault/intent",
            json={
                "prompt": "Is there a historical error in scene 19?",
                "active_work_id": book_a,
                "lane": "story-coach-pro",
            },
            headers=h2,
        )
        assert r_hist.status_code == 200
        prompt_hist = captured_prompts[-1]
        assert "LIVE DIAGNOSTICS" in prompt_hist
        assert "Silver Comet" in prompt_hist and "1910" in prompt_hist and "1932" in prompt_hist

        # --- Steps 7-8: Apply correction -> supersession + revision bump + prompt update ---
        b_before = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        rev_before = work_revision(b_before)
        old_mara_id = next(
            e["id"]
            for e in b_before["entries"]
            if e["name"] == "Mara" and (e.get("status") or "active") == "active"
        )

        corr = c2.post(
            f"/api/vault/works/{book_a}/proposals/apply",
            json={
                "expected_revision": rev_before,
                "proposals": [
                    {
                        "kind": "character_sheet",
                        "title": "Update Mara",
                        "base_revision": rev_before,
                        "payload": {
                            "name": "Mara",
                            "summary": "Mara can read, but only in French.",
                        },
                    }
                ],
            },
            headers=h2,
        )
        assert corr.status_code == 200 and corr.json()["ok"] is True
        b_after = corr.json()["bundle"]
        rev_after = work_revision(b_after)
        assert rev_after != rev_before

        mara_entries = [e for e in b_after["entries"] if e["name"] == "Mara"]
        active_mara = [e for e in mara_entries if e["status"] == "active"]
        superseded_mara = [e for e in mara_entries if e["status"] == "superseded"]
        assert len(active_mara) == 1 and len(superseded_mara) == 1
        assert superseded_mara[0]["id"] == old_mara_id
        assert active_mara[0]["supersedes_id"] == old_mara_id
        assert "only in French" in active_mara[0]["summary"]

        c2.post(
            "/api/vault/intent",
            json={
                "prompt": "What must we remember about Mara in scene 19?",
                "active_work_id": book_a,
                "lane": "story-coach-pro",
            },
            headers=h2,
        )
        prompt_corrected = captured_prompts[-1]
        assert "Mara can read, but only in French." in prompt_corrected
        assert "Mara cannot read." not in prompt_corrected

        # --- Steps 9-10: Work-scoped Undo restores prior fact & Redo re-applies cleanly ---
        undo_resp = c2.post("/api/vault/undo", json={"work_id": book_a}, headers=h2)
        assert undo_resp.status_code == 200 and undo_resp.json()["ok"] is True
        b_undone = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        rev_undone = work_revision(b_undone)
        assert rev_undone != rev_after
        active_after_undo = [
            e for e in b_undone["entries"] if e["name"] == "Mara" and e["status"] == "active"
        ]
        assert len(active_after_undo) == 1 and active_after_undo[0]["id"] == old_mara_id

        c2.post(
            "/api/vault/intent",
            json={
                "prompt": "What must we remember about Mara in scene 19?",
                "active_work_id": book_a,
                "lane": "story-coach-pro",
            },
            headers=h2,
        )
        prompt_undone = captured_prompts[-1]
        assert "Mara cannot read. She recognizes the seal by touch." in prompt_undone
        assert "only in French" not in prompt_undone

        redo_resp = c2.post("/api/vault/redo", json={"work_id": book_a}, headers=h2)
        assert redo_resp.status_code == 200 and redo_resp.json()["ok"] is True
        b_redone = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        assert work_revision(b_redone) != rev_undone
        assert any(
            e["name"] == "Mara" and e["status"] == "active" and "only in French" in e["summary"]
            for e in b_redone["entries"]
        )

        # Distinct validity interval (character growth over story time) coexists cleanly.
        arc_resp = c2.post(
            f"/api/vault/worlds/{world_a}/entries",
            json={
                "truth_mode": "fictional_canon",
                "entry_type": "character",
                "name": "Mara",
                "valid_from": "Act III",
                "summary": "Mara learns to read English letters in Act III.",
            },
            headers=h2,
        )
        assert arc_resp.status_code == 200
        b_arc = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        active_mara_arc = [
            e for e in b_arc["entries"] if e["name"] == "Mara" and e["status"] == "active"
        ]
        assert len(active_mara_arc) == 2
        assert {e["valid_from"] for e in active_mara_arc} == {"", "Act III"}

        # Mixed manual + coach edits: newer manual supersession blocks stale work-scoped Undo
        # so an obsolete fact can never be resurrected alongside the current active fact.
        assert (
            c2.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Mara",
                    "summary": "Mara reads both French and Latin fluently.",
                },
                headers=h2,
            ).status_code
            == 200
        )
        stale_undo = c2.post("/api/vault/undo", json={"work_id": book_a}, headers=h2).json()
        assert stale_undo["ok"] is False and "supersede" in stale_undo["message"].lower()
        b_safe = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        base_active_mara = [
            e
            for e in b_safe["entries"]
            if e["name"] == "Mara" and e["status"] == "active" and e["valid_from"] == ""
        ]
        assert len(base_active_mara) == 1 and "French and Latin" in base_active_mara[0]["summary"]
        # Once the newer manual world edit is undone, work-scoped Undo succeeds cleanly.
        assert app2.state.host.vault.undo(scope=f"world:{world_a}")["ok"] is True
        clean_undo = c2.post("/api/vault/undo", json={"work_id": book_a}, headers=h2).json()
        assert clean_undo["ok"] is True
        b_restored = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        restored_base_mara = [
            e
            for e in b_restored["entries"]
            if e["name"] == "Mara" and e["status"] == "active" and e["valid_from"] == ""
        ]
        assert len(restored_base_mara) == 1 and "cannot read" in restored_base_mara[0]["summary"]

        # Work-scoped Redo conflict guard: applying a proposal, undoing it, adding a newer manual
        # entry with the same identity, and calling Redo must NOT create duplicate active entries.
        add_elena = c2.post(
            f"/api/vault/works/{book_a}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "character_sheet",
                        "title": "Add Elena",
                        "payload": {"name": "Elena", "summary": "Elena A from coach."},
                    }
                ]
            },
            headers=h2,
        )
        assert add_elena.status_code == 200
        assert c2.post("/api/vault/undo", json={"work_id": book_a}, headers=h2).json()["ok"] is True
        assert (
            c2.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Elena",
                    "summary": "Elena C added manually.",
                },
                headers=h2,
            ).status_code
            == 200
        )
        stale_redo = c2.post("/api/vault/redo", json={"work_id": book_a}, headers=h2).json()
        assert stale_redo["ok"] is False and "supersede" in stale_redo["message"].lower()
        b_elena = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        active_elena = [
            e for e in b_elena["entries"] if e["name"] == "Elena" and e["status"] == "active"
        ]
        assert len(active_elena) == 1 and "Elena C" in active_elena[0]["summary"]

        # Multi-proposal atomic batch with two successive updates to the same character MUST undo cleanly.
        batch_resp = c2.post(
            f"/api/vault/works/{book_a}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "character_sheet",
                        "title": "Add Tomas v1",
                        "payload": {"name": "Tomas", "summary": "Tomas draft 1."},
                    },
                    {
                        "kind": "character_sheet",
                        "title": "Update Tomas v2",
                        "payload": {"name": "Tomas", "summary": "Tomas draft 2."},
                    },
                ]
            },
            headers=h2,
        )
        assert batch_resp.status_code == 200
        batch_undo = c2.post("/api/vault/undo", json={"work_id": book_a}, headers=h2).json()
        assert batch_undo["ok"] is True
        b_tomas = c2.get(f"/api/vault/works/{book_a}").json()["bundle"]
        assert [e for e in b_tomas["entries"] if e["name"] == "Tomas"] == []

        # --- Step 11: Unrelated novel (Book B) has zero leakage of Mara or Book A memory ---
        world_b = app2.state.host.vault.create_world(name="Unrelated World B")["id"]
        book_b = c2.post(
            "/api/vault/works",
            json={"title": "Glass Harbor", "world_id": world_b},
            headers=h2,
        ).json()["bundle"]["work"]["id"]
        c2.post(
            "/api/vault/intent",
            json={
                "prompt": "What must we remember about Mara in scene 19?",
                "active_work_id": book_b,
                "lane": "story-coach-pro",
            },
            headers=h2,
        )
        prompt_b = captured_prompts[-1]
        # Strip the trailing AUTHOR SAYS echo before checking retrieved context leakage.
        ctx_b = prompt_b.split("AUTHOR SAYS:", 1)[0]
        assert "cannot read" not in ctx_b
        assert "only in French" not in ctx_b
        assert "wax crest" not in ctx_b
        assert "Silver Comet" not in ctx_b
        assert "Act III midpoint" not in ctx_b
        assert "crimson tallow" not in ctx_b
    finally:
        app2.state.host.close()
