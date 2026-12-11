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
