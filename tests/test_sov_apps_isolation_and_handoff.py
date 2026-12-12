"""Regression tests for SOV-APPS strict work isolation, app-namespaced ScopeRegistry, and honest release handoff."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.plugins import ScopeRegistry, ScopeRule, load_pack_metadata
from sov_shell.web import create_app


def test_two_books_strict_work_isolation_undo_session_and_revision_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "iso_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}

        a_id = client.post(
            "/api/vault/works", json={"title": "Harbor Alpha"}, headers=headers
        ).json()["bundle"]["work"]["id"]
        b_id = client.post(
            "/api/vault/works", json={"title": "Cipher Beta"}, headers=headers
        ).json()["bundle"]["work"]["id"]

        # Interleave edits in A then B
        client.patch(
            f"/api/vault/works/{a_id}",
            json={"patch": {"title": "Harbor Alpha v2"}},
            headers=headers,
        )
        client.patch(
            f"/api/vault/works/{b_id}", json={"patch": {"title": "Cipher Beta v2"}}, headers=headers
        )

        # Saying "undo that" in Book A MUST undo Book A and leave Book B untouched!
        u_a = client.post(
            "/api/vault/intent",
            json={"prompt": "undo that", "active_work_id": a_id},
            headers=headers,
        )
        assert u_a.status_code == 200 and u_a.json()["ok"] is True
        assert (
            client.get(f"/api/vault/works/{a_id}").json()["bundle"]["work"]["title"]
            == "Harbor Alpha"
        )
        assert (
            client.get(f"/api/vault/works/{b_id}").json()["bundle"]["work"]["title"]
            == "Cipher Beta v2"
        )

        # Separate work-scoped AI sessions: Book A turns never leak into Book B session!
        seen_scopes: list[str] = []
        orig_handle = app.state.host.handle_prompt

        def _spy_prompt(msg: str, **kw):
            seen_scopes.append(str(kw.get("scope") or ""))
            return {
                "reply": (
                    "Proposal ready.\n```codex-proposals\n"
                    '[{"kind":"vision_patch","title":"Set Logline","payload":{"logline":"Storm over pier."}}]\n'
                    "```"
                ),
                "model": "stub",
            }

        monkeypatch.setattr(app.state.host, "handle_prompt", _spy_prompt)
        resp_a = client.post(
            "/api/vault/intent",
            json={"prompt": "ALPHA_MARKER_999 help me", "active_work_id": a_id},
            headers=headers,
        ).json()
        client.post(
            "/api/vault/intent",
            json={"prompt": "BETA_MARKER_777 help me", "active_work_id": b_id},
            headers=headers,
        )
        assert seen_scopes == [f"work:{a_id}", f"work:{b_id}"]
        monkeypatch.setattr(app.state.host, "handle_prompt", orig_handle)
        sid_a = app.state.host.session_for(f"work:{a_id}")
        sid_b = app.state.host.session_for(f"work:{b_id}")
        assert sid_a != sid_b

        # Proposals carry base_revision; section edits ALSO invalidate stale proposals,
        # batch validation rejects ANY stale item, and cross-work swain_backfill is blocked!
        props = resp_a["proposals"]
        assert props and props[0]["base_revision"]
        b_sec = client.post(
            f"/api/vault/works/{b_id}/sections",
            json={"title": "Book B Scene", "prose": "B prose"},
            headers=headers,
        ).json()["section"]["id"]
        cross_swain = client.post(
            f"/api/vault/works/{a_id}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "swain_backfill",
                        "base_revision": props[0]["base_revision"],
                        "payload": {"section_id": b_sec, "swain": {"goal": "Hijack B"}},
                    }
                ]
            },
            headers=headers,
        )
        assert (
            cross_swain.status_code == 403 and "section_not_in_work" in cross_swain.json()["detail"]
        )

        mixed_batch = client.post(
            f"/api/vault/works/{a_id}/proposals/apply",
            json={
                "proposals": [
                    {
                        "kind": "vision_patch",
                        "base_revision": props[0]["base_revision"],
                        "payload": {"logline": "fresh"},
                    },
                    {
                        "kind": "vision_patch",
                        "base_revision": "stale-rev",
                        "payload": {"logline": "stale"},
                    },
                ]
            },
            headers=headers,
        )
        assert (
            mixed_batch.status_code == 422
            and "stale_proposal_revision" in mixed_batch.json()["detail"]
        )

        client.post(
            f"/api/vault/works/{a_id}/sections", json={"title": "New Scene"}, headers=headers
        )
        stale_apply = client.post(
            f"/api/vault/works/{a_id}/proposals/apply",
            json={"proposals": props},
            headers=headers,
        )
        assert stale_apply.status_code == 422
        assert "stale_proposal_revision" in stale_apply.json()["detail"]

        # Intent shortcuts MUST evaluate lazily: "Create a novel called Milestone" MUST NOT mutate active book A!
        before_draft_a = client.get(f"/api/vault/works/{a_id}").json()["bundle"]["work"][
            "active_draft_name"
        ]
        cr_ms = client.post(
            "/api/vault/intent",
            json={"prompt": "Create a novel called Milestone", "active_work_id": a_id},
            headers=headers,
        )
        assert cr_ms.status_code == 200 and cr_ms.json()["action"] == "open_work"
        after_draft_a = client.get(f"/api/vault/works/{a_id}").json()["bundle"]["work"][
            "active_draft_name"
        ]
        assert after_draft_a == before_draft_a
    finally:
        app.state.host.close()


def test_app_namespaced_scope_registry_loads_manual_smith_alongside_codex() -> None:
    repos = Path(__file__).resolve().parents[2]
    pack_dirs = [
        repos / "the-infinite-codex" / "packs" / "codex-sage",
        repos / "sov-cover" / "packs" / "cover-studio",
        repos / "sov-pub-kit" / "packs" / "publish-desk",
    ]
    manual_pack = repos / "sov-manual" / "packs" / "manual-smith"
    if manual_pack.is_dir():
        pack_dirs.append(manual_pack)
        manifests, scopes, _, _ = load_pack_metadata(pack_dirs)
        assert any(m["app_id"] == "sov-manual" for m in manifests)
    else:
        scopes = ScopeRegistry(
            [ScopeRule("manual.", "book:", "book_slug", "slug", frozenset({"manual.list_books"}))]
        )
    # Codex and Manual Smith coexist cleanly with zero `book:` collision!
    scopes.validate_call("codex.export_book_brief", {"story_id": 1}, "book:1")
    scopes.validate_call("codex.export_book_brief", {"story_id": 1}, "codex:book:1")
    scopes.validate_call(
        "manual.build_book",
        {"book_slug": "inside-sovereignworks"},
        "manual:book:inside-sovereignworks",
    )
    scopes.validate_call(
        "manual.build_book", {"book_slug": "inside-sovereignworks"}, "book:inside-sovereignworks"
    )
    with pytest.raises(ValueError):
        scopes.validate_call(
            "codex.export_book_brief", {"story_id": 1}, "book:inside-sovereignworks"
        )
    with pytest.raises(ValueError):
        ScopeRegistry([ScopeRule("codex.", "doc:", "id", "slug")])


def test_honest_release_handoff_blocks_planning_notes_groups_chapters_and_syncs_cover_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "pub_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}

        wid = client.post("/api/vault/works", json={"title": "The Harbor"}, headers=headers).json()[
            "bundle"
        ]["work"]["id"]
        # 1. Planning-only scene MUST NOT leak into EPUB; staging returns ok=False & blocked!
        client.post(
            f"/api/vault/works/{wid}/sections",
            json={
                "title": "Outline Beat",
                "chapter_title": "Chapter 1",
                "beat_goal": "AUTHOR NOTE replace this outline with prose",
                "prose": "",
            },
            headers=headers,
        )
        blocked = client.post(
            f"/api/vault/works/{wid}/publish/stage", json={}, headers=headers
        ).json()
        assert blocked["ok"] is False
        assert blocked["status"] == "blocked"
        assert blocked["blockers"]

        # 2. Add two drafted scenes in Chapter 1 -> grouped cleanly, planning note excluded!
        client.post(
            f"/api/vault/works/{wid}/sections",
            json={
                "title": "Scene 1A",
                "chapter_title": "Chapter 1: Dawn",
                "prose": "FIRST_SCENE_TOKEN Mara lit the brass lamp as rain lashed the granite jetty.",
            },
            headers=headers,
        )
        client.post(
            f"/api/vault/works/{wid}/sections",
            json={
                "title": "Sequel 1B",
                "chapter_title": "Chapter 1: Dawn",
                "prose": "SECOND_SEQUEL_TOKEN She counted the missing ledger pages before sunrise.",
            },
            headers=headers,
        )
        # 3. Sync cover, then rename work -> CoverStore brief & rendered package MUST reflect new title!
        cov1 = client.post(f"/api/vault/works/{wid}/cover/sync", json={}, headers=headers).json()
        pid = cov1["cover_project_id"]
        client.patch(
            f"/api/vault/works/{wid}",
            json={"patch": {"title": "The New Harbor", "paper_stock": "white"}},
            headers=headers,
        )
        proj = app.state.host.cover_store.get_project(pid)
        assert proj["brief"]["title"] == "The New Harbor"
        assert proj["brief"]["paper_type"] == "white"

        staged = client.post(
            f"/api/vault/works/{wid}/publish/stage", json={}, headers=headers
        ).json()
        assert staged["ok"] is True
        assert staged["status"] == "ready_for_review"
        assert staged["cover"]["package"]["book_title"] == "The New Harbor"
        epub_path = Path(staged["staged"]["release"]["epub_path"])
        with zipfile.ZipFile(epub_path, "r") as zf:
            xhtml = "\n".join(
                zf.read(n).decode("utf-8", errors="ignore")
                for n in zf.namelist()
                if n.endswith(".xhtml") and not n.endswith("nav.xhtml")
            )
        assert "FIRST_SCENE_TOKEN" in xhtml and "SECOND_SEQUEL_TOKEN" in xhtml
        assert "AUTHOR NOTE" not in xhtml
        assert len(staged["staged"]["release"]["chapters"]) == 1
    finally:
        app.state.host.close()
