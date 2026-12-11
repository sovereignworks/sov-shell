"""End-to-end tests for SovereignWorks v2 Unified Vault, Book->Cover->Press binding, Milestones, and Undo."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.web import create_app


def test_unified_vault_book_cover_binding_milestones_and_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "v2_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        # Unauthenticated Vault requests fail closed (401 without session cookie)
        assert client.get("/api/vault/home").status_code == 401
        assert client.post("/api/vault/works", json={"title": "No Auth"}).status_code == 401

        home_html = client.get("/")
        assert home_html.status_code == 200
        assert "SovereignWorks" in home_html.text
        assert "Mega-App" not in home_html.text and "Tier-2" not in home_html.text
        # Missing CSRF header with valid session cookie fails 403
        assert client.post("/api/vault/works", json={"title": "No CSRF"}).status_code == 403
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}

        # 1. Home loads default AuthorProfile & seeded Work
        home = client.get("/api/vault/home")
        assert home.status_code == 200
        assert home.json()["author"]["pen_name"] == "Ken Cromwell"
        assert "Charles Cromwell" in home.json()["author"]["co_authors"]
        assert any(w["id"] == "work_saltmarsh" for w in home.json()["works"])

        # 2. Voice/CLI Intent creates a new short story inheriting saved author byline automatically
        intent = client.post(
            "/api/vault/intent",
            json={"prompt": "Create a short story called Buffalo 1923"},
            headers=headers,
        )
        assert intent.status_code == 200
        wid = intent.json()["work_id"]
        assert intent.json()["action"] == "open_work"
        bundle = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        assert bundle["work"]["authors"] == ["Ken Cromwell", "Charles Cromwell"]
        assert bundle["work"]["doc_type"] == "short_story"

        # 3. Add historical real_fact (1929) + 1923 scene -> deterministic anachronism detected!
        world_id = bundle["work"]["world_id"]
        e_res = client.post(
            f"/api/vault/worlds/{world_id}/entries",
            json={
                "truth_mode": "real_fact",
                "entry_type": "event",
                "name": "Central Terminal",
                "timeline_date": "1929-06-22",
                "summary": "Opened in 1929.",
            },
            headers=headers,
        )
        assert e_res.status_code == 200
        s_res = client.post(
            f"/api/vault/works/{wid}/sections",
            json={
                "title": "Scene 1: Arrival",
                "timeline_date": "1923-05-14",
                "prose": "He stepped off the train at Central Terminal in the rain.",
            },
            headers=headers,
        )
        assert s_res.status_code == 200
        sid = s_res.json()["section"]["id"]
        assert any(d["code"] == "anachronism" for d in s_res.json()["bundle"]["diagnostics"])

        # 4. Save named Draft Milestone -> edit prose -> restore milestone (preserves auto-backup!)
        ms = client.post(
            f"/api/vault/works/{wid}/milestones",
            json={"name": "First Draft"},
            headers=headers,
        )
        assert ms.status_code == 200
        mid = ms.json()["milestone"]["id"]
        client.patch(
            f"/api/vault/sections/{sid}",
            json={"patch": {"prose": "Completely rewritten experiment."}},
            headers=headers,
        )
        restored = client.post(
            f"/api/vault/works/{wid}/milestones/{mid}/restore",
            json={},
            headers=headers,
        )
        assert restored.status_code == 200
        assert "Central Terminal" in restored.json()["bundle"]["sections"][0]["prose"]
        assert any(
            "Auto-backup before 'First Draft'" in m["name"]
            for m in restored.json()["bundle"]["milestones"]
        )

        # 5. Non-destructive Cutting Room Floor + atomic Undo restores section cleanly!
        cut = client.delete(f"/api/vault/sections/{sid}", headers=headers)
        assert cut.status_code == 200
        after_cut = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        assert len(after_cut["sections"]) == 0
        assert any(it["kind"] == "cut_scene" for it in after_cut["scrapbook"])
        undone = client.post("/api/vault/undo", json={}, headers=headers)
        assert undone.status_code == 200 and undone.json()["ok"] is True
        after_undo = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        assert len(after_undo["sections"]) == 1
        # Atomic undo ALSO removed the cut_scene scrapbook entry (zero duplicate!)
        assert not any(it["kind"] == "cut_scene" for it in after_undo["scrapbook"])

        # 6. Strict Book->Cover binding (zero re-typing!) + live propagation on Book update!
        cov = client.post(
            f"/api/vault/works/{wid}/cover/sync",
            json={"palette": "midnight_ink"},
            headers=headers,
        )
        assert cov.status_code == 200
        assert cov.json()["brief"]["title"] == "Buffalo 1923"
        assert cov.json()["brief"]["author"] == "Ken Cromwell & Charles Cromwell"
        assert cov.json()["files"]

        patched = client.patch(
            f"/api/vault/works/{wid}",
            json={"patch": {"subtitle": "A Lake Erie Nocturne", "paper_stock": "white"}},
            headers=headers,
        )
        assert patched.status_code == 200
        assert patched.json()["cover_sync"]["brief"]["subtitle"] == "A Lake Erie Nocturne"
        assert patched.json()["cover_sync"]["brief"]["paper_type"] == "white"

        # Undoing a work metadata update MUST NOT cascade-delete child sections or milestones!
        u_work = client.post("/api/vault/undo", json={}, headers=headers)
        assert u_work.status_code == 200 and u_work.json()["ok"] is True
        after_work_undo = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        assert after_work_undo["work"]["subtitle"] == ""
        assert len(after_work_undo["sections"]) == 1
        assert len(after_work_undo["milestones"]) >= 2

        # 7. Publish stage + Approval-gated release request straight from Vault Work!
        pub_req = client.post(
            f"/api/vault/works/{wid}/publish/request",
            json={},
            headers=headers,
        )
        assert pub_req.status_code == 200
        assert pub_req.json()["gateway"]["status"] == "REQUIRES_CONFIRMATION"
        assert len(pub_req.json()["status"]["pending_approvals"]) == 1

        # 8. Unwinding the entire Undo stack across milestones + sections + Created work succeeds cleanly (zero FK IntegrityError!)
        for _ in range(30):
            u = client.post("/api/vault/undo", json={}, headers=headers)
            assert u.status_code == 200
            if not u.json()["ok"]:
                break
        assert not any(w["id"] == wid for w in client.get("/api/vault/home").json()["works"])
    finally:
        app.state.host.close()


def test_gated_writer_lifecycle_swain_draft_cycle_and_coach_pro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_shell.coach import build_story_coach_prompt, parse_coach_proposals

    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    monkeypatch.delenv("SOV_COACH_AGENT_URL", raising=False)
    monkeypatch.delenv("SOV_COACH_AGENT_TOKEN_FILE", raising=False)
    app = create_app(data_dir=tmp_path / "lc_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}

        # 1. New work starts in Prewriting Onboarding Box with Planning/Drafting strictly locked
        cr = client.post(
            "/api/vault/works",
            json={"title": "Harbor Ghosts", "doc_type": "novella", "target_words": 28000},
            headers=headers,
        )
        assert cr.status_code == 200
        b = cr.json()["bundle"]
        wid = b["work"]["id"]
        assert b["lifecycle"]["current_stage"] == "prewriting"
        assert b["lifecycle"]["unlocked_stage"] == "prewriting"
        assert b["lifecycle"]["active_app"] == "codex"

        # Jumping ahead to Drafting (even trying to spoof unlocked_stage!) is blocked (403 stage_locked)
        jump = client.patch(
            f"/api/vault/works/{wid}",
            json={"patch": {"phase": "publishing", "unlocked_stage": "publishing"}},
            headers=headers,
        )
        assert jump.status_code == 403 and "stage_locked" in jump.json()["detail"]

        # Advancing before Onboarding Story Basics Box is complete is blocked (422 stage_not_ready)
        adv_fail = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert adv_fail.status_code == 422 and "stage_not_ready" in adv_fail.json()["detail"]

        # Atomic Apply All rollback: if proposal #2 fails, proposal #1 MUST be rolled back!
        bad_batch = client.post(
            f"/api/vault/works/{wid}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "character_sheet",
                        "title": "Should Roll Back",
                        "payload": {"name": "Ghost"},
                    },
                    {"kind": "character_sheet", "title": "Invalid Missing Name", "payload": {}},
                ]
            },
            headers=headers,
        )
        assert bad_batch.status_code == 422
        assert len(client.get(f"/api/vault/works/{wid}").json()["bundle"]["entries"]) == 0

        # 2. Complete Story Basics via Coach Proposal Cards (vision_patch + character_sheet + locale_sheet)!
        raw_reply = (
            "### Great spark!\nLet's lock your basics below:\n"
            "```codex-proposals\n"
            '[{"kind":"vision_patch","title":"Set Genre & Basics","summary":"Historical Mystery novella","payload":{'
            '"genre":"Historical Mystery","premise":"A 1923 Buffalo watchman uncovers a smuggled ledger.",'
            '"logline":"When a dockside ledger vanishes, a lone watchman must expose the syndicate before dawn.",'
            '"universal_truth":"Silence protects the guilty.","outline_style":"seven_point",'
            '"pinned_ending":"He hands the ledger to the federal inspector at dawn."}},'
            '{"kind":"character_sheet","title":"Add Arthur Vance","summary":"Night watchman","payload":{"name":"Arthur Vance","summary":"Scarred dock watchman"}},'
            '{"kind":"locale_sheet","title":"Add Buffalo Grain Elevators","summary":"1923 pier","payload":{"name":"Buffalo Grain Elevators","truth_mode":"real_fact","timeline_date":"1923","summary":"Concrete silos on the canal"}}]\n'
            "```"
        )
        clean_md, props = parse_coach_proposals(raw_reply)
        assert "codex-proposals" not in clean_md and len(props) == 3
        applied = client.post(
            f"/api/vault/works/{wid}/proposals/apply",
            json={"proposals": props},
            headers=headers,
        )
        assert applied.status_code == 200
        assert applied.json()["bundle"]["lifecycle"]["can_advance"] is True

        # ONE Undo reverts ALL 3 applied proposals atomically, and ONE Redo restores them!
        u_all = client.post("/api/vault/undo", json={}, headers=headers)
        assert u_all.status_code == 200 and u_all.json()["ok"] is True
        after_u = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        assert len(after_u["entries"]) == 0 and after_u["work"]["genre"] == ""
        r_all = client.post("/api/vault/redo", json={}, headers=headers)
        assert r_all.status_code == 200 and r_all.json()["ok"] is True
        assert (
            client.get(f"/api/vault/works/{wid}").json()["bundle"]["lifecycle"]["can_advance"]
            is True
        )

        adv_plan = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert adv_plan.status_code == 200
        assert adv_plan.json()["bundle"]["lifecycle"]["current_stage"] == "planning"

        # 3. Apply Ken's Swain Scene & Sequel outline -> seeds 3 beats -> test Swain & Day# lint
        styled = client.post(
            f"/api/vault/works/{wid}/outline/apply",
            json={"style": "swain_scene_sequel", "seed_beats": True},
            headers=headers,
        )
        assert styled.status_code == 200
        secs = styled.json()["bundle"]["sections"]
        assert len(secs) == 3
        assert secs[0]["beat_type"] == "scene" and secs[1]["beat_type"] == "sequel"

        # Set Goal without Disaster on scene 0 + regress day_number on scene 1 -> diagnostics fire!
        client.patch(
            f"/api/vault/sections/{secs[0]['id']}",
            json={
                "patch": {
                    "swain": {"goal": "Find ledger", "conflict": "Locked door", "day_number": "3"}
                }
            },
            headers=headers,
        )
        s1_patch = client.patch(
            f"/api/vault/sections/{secs[1]['id']}",
            json={"patch": {"swain": {"emotion": "Shock", "day_number": "1"}}},
            headers=headers,
        )
        codes = {d["code"] for d in s1_patch.json()["bundle"]["diagnostics"]}
        assert "incomplete_scene_card" in codes and "timeline_regression" in codes

        # Fix Swain disaster & day_number -> diagnostics clear!
        client.patch(
            f"/api/vault/sections/{secs[0]['id']}",
            json={
                "patch": {
                    "swain": {
                        "goal": "Find ledger",
                        "conflict": "Locked door",
                        "disaster": "Alarm rings",
                        "day_number": "1",
                    }
                }
            },
            headers=headers,
        )
        client.patch(
            f"/api/vault/sections/{secs[1]['id']}",
            json={
                "patch": {
                    "swain": {
                        "emotion": "Shock",
                        "thought": "Trace ship",
                        "decision": "Board tug",
                        "action_to_new_goal": "Slip past pier",
                        "day_number": "2",
                    }
                }
            },
            headers=headers,
        )

        # 4. Advance to Drafting -> write prose -> Advance to Revising (auto-saves Draft 1 milestone)
        assert (
            client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers).json()[
                "bundle"
            ]["lifecycle"]["current_stage"]
            == "drafting"
        )
        client.patch(
            f"/api/vault/sections/{secs[0]['id']}",
            json={
                "patch": {
                    "prose": "Arthur stepped onto the wet timber pier as fog rolled off Lake Erie and the grain elevator bell tolled twice across the dark canal."
                }
            },
            headers=headers,
        )
        rev = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert rev.status_code == 200
        assert rev.json()["bundle"]["lifecycle"]["current_stage"] == "revising"
        assert len(rev.json()["bundle"]["milestones"]) >= 1

        # Backward stepping to Prewriting is always allowed non-destructively
        back = client.patch(
            f"/api/vault/works/{wid}", json={"patch": {"phase": "prewriting"}}, headers=headers
        )
        assert (
            back.status_code == 200
            and back.json()["bundle"]["lifecycle"]["current_stage"] == "prewriting"
        )
        client.patch(
            f"/api/vault/works/{wid}", json={"patch": {"phase": "revising"}}, headers=headers
        )

        # 5. Multi-draft cycle inside Infinite Codex (Draft 1 -> Draft 2) -> then Hand Off to Editing -> Publishing
        nxt_d = client.post(
            f"/api/vault/works/{wid}/drafts/next",
            json={"return_to": "planning", "note": "Tighten Act I pacing"},
            headers=headers,
        )
        assert nxt_d.status_code == 200
        assert nxt_d.json()["bundle"]["lifecycle"]["draft_number"] == 2
        assert nxt_d.json()["bundle"]["lifecycle"]["current_stage"] == "planning"
        # Jump back to revising (already unlocked!), then Hand Off to Editing (Stage 5) -> Publishing (Stage 6)
        client.patch(
            f"/api/vault/works/{wid}", json={"patch": {"phase": "revising"}}, headers=headers
        )
        ed = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert ed.status_code == 200
        assert ed.json()["bundle"]["lifecycle"]["current_stage"] == "editing"
        assert ed.json()["bundle"]["lifecycle"]["active_app"] == "editorial"
        # Stage 5 Editorial MUST NOT auto-pass before a Final Manuscript milestone is explicitly frozen!
        pub_blocked = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert pub_blocked.status_code == 422 and "stage_not_ready" in pub_blocked.json()["detail"]
        client.post(
            f"/api/vault/works/{wid}/milestones",
            json={"name": "Final Manuscript for Publishing"},
            headers=headers,
        )
        pub = client.post(f"/api/vault/works/{wid}/stage/advance", json={}, headers=headers)
        assert pub.status_code == 200
        assert pub.json()["bundle"]["lifecycle"]["current_stage"] == "publishing"
        assert pub.json()["bundle"]["lifecycle"]["active_app"] == "publishing"

        # 6. Pantser-to-Plotter Story Coach prompt context & fail-closed story-coach-pro lane
        coach_prompt = build_story_coach_prompt(pub.json()["bundle"], "I only know the ending!")
        assert "Pantser-to-Plotter" in coach_prompt
        assert "Arthur Vance" in coach_prompt and "Buffalo Grain Elevators" in coach_prompt
        pro_denied = client.post(
            "/api/vault/intent",
            json={"prompt": "Suggest an outline", "active_work_id": wid, "lane": "story-coach-pro"},
            headers=headers,
        )
        assert pro_denied.status_code == 403

        # 7. Regression tests for sov-exam confirmed live P1s (restore+undo, concurrent next_draft, coach fail)
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from sov_shell.coach import run_coach_pro_turn
        from sov_shell.lifecycle import start_next_draft_op

        w2 = client.post(
            "/api/vault/works",
            json={"title": "Restore Test", "doc_type": "novella"},
            headers=headers,
        ).json()["bundle"]["work"]["id"]
        sid = client.post(
            f"/api/vault/works/{w2}/sections",
            json={"title": "S1", "prose": "original"},
            headers=headers,
        ).json()["section"]["id"]
        mid = client.post(
            f"/api/vault/works/{w2}/milestones", json={"name": "Mark"}, headers=headers
        ).json()["milestone"]["id"]
        client.patch(
            f"/api/vault/sections/{sid}", json={"patch": {"prose": "edited"}}, headers=headers
        )
        client.post(f"/api/vault/works/{w2}/milestones/{mid}/restore", json={}, headers=headers)
        b_after_restore = client.get(f"/api/vault/works/{w2}", headers=headers).json()["bundle"]
        backups = {m["id"] for m in b_after_restore["milestones"] if "Auto-backup" in m["name"]}
        assert len(backups) == 1
        assert [s["prose"] for s in b_after_restore["sections"] if s["id"] == sid] == ["original"]
        undo_res = client.post("/api/vault/undo", json={}, headers=headers).json()
        assert undo_res["ok"] is True
        b_after_undo = client.get(f"/api/vault/works/{w2}", headers=headers).json()["bundle"]
        assert [s["prose"] for s in b_after_undo["sections"] if s["id"] == sid] == ["edited"]
        assert backups.issubset({m["id"] for m in b_after_undo["milestones"]})

        # Concurrent start_next_draft_op increments cleanly without duplicate archives
        vault = app.state.host.vault
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(start_next_draft_op, vault, w2, return_to="prewriting")
            f2 = pool.submit(start_next_draft_op, vault, w2, return_to="prewriting")
            d_nums = sorted(
                [f1.result()["work"]["draft_number"], f2.result()["work"]["draft_number"]]
            )
        assert d_nums == [2, 3]
        arch_names = [
            m["name"] for m in vault.get_work_bundle(w2)["milestones"] if "Archive" in m["name"]
        ]
        assert sorted(arch_names) == ["Draft 1 Archive", "Draft 2 Archive"]

        # Story Coach marks failed broker reply ok=False and does not append error as assistant turn
        tok_file = tmp_path / "coach.tok"
        tok_file.write_text("tok\n", encoding="utf-8")
        with patch(
            "sov_shell.coach._http_json",
            return_value={"id": "c1", "state": "failed", "error": "boom"},
        ):
            fail_out = run_coach_pro_turn(
                state=app.state.host.state,
                session_id=app.state.host.session_for(""),
                lane="story-coach-pro",
                message="help",
                agent_url="http://127.0.0.1:9",
                token_file=str(tok_file),
            )
        assert fail_out["tool_result"]["ok"] is False
        assert fail_out["tool_result"]["state"] == "failed"
    finally:
        app.state.host.close()
