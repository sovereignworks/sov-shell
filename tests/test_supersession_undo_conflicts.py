"""Regression tests for supersession validity intervals, batch Undo, and stale Undo/Redo guards."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.web import create_app


def test_supersession_intervals_batch_undo_and_stale_undo_redo_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "supersession_guard_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        hdr = {"X-Sov-Shell-Token": app.state.csrf_token}

        work = client.post("/api/vault/works", json={"title": "Canon Guard"}, headers=hdr).json()[
            "bundle"
        ]["work"]
        book_a, world_a = str(work["id"]), str(work["world_id"])

        # Seed Mara A manually, then supersede via Story Coach proposal (Mara B).
        assert (
            client.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Mara",
                    "summary": "Mara cannot read.",
                },
                headers=hdr,
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/vault/works/{book_a}/proposals/apply",
                json={
                    "proposals": [
                        {
                            "kind": "character_sheet",
                            "title": "Update Mara",
                            "payload": {"name": "Mara", "summary": "Mara reads only French."},
                        }
                    ]
                },
                headers=hdr,
            ).status_code
            == 200
        )

        # Distinct validity interval (character arc growth over story time) coexists cleanly.
        assert (
            client.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Mara",
                    "valid_from": "Act III",
                    "summary": "Mara learns to read English letters in Act III.",
                },
                headers=hdr,
            ).status_code
            == 200
        )
        b_arc = client.get(f"/api/vault/works/{book_a}").json()["bundle"]
        active_mara_arc = [
            e for e in b_arc["entries"] if e["name"] == "Mara" and e["status"] == "active"
        ]
        assert len(active_mara_arc) == 2
        assert {e["valid_from"] for e in active_mara_arc} == {"", "Act III"}

        # Mixed manual + coach edits: newer manual supersession blocks stale work-scoped Undo.
        assert (
            client.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Mara",
                    "summary": "Mara reads both French and Latin fluently.",
                },
                headers=hdr,
            ).status_code
            == 200
        )
        stale_undo = client.post("/api/vault/undo", json={"work_id": book_a}, headers=hdr).json()
        assert stale_undo["ok"] is False and "supersede" in stale_undo["message"].lower()
        b_safe = client.get(f"/api/vault/works/{book_a}").json()["bundle"]
        base_active_mara = [
            e
            for e in b_safe["entries"]
            if e["name"] == "Mara" and e["status"] == "active" and e["valid_from"] == ""
        ]
        assert len(base_active_mara) == 1 and "French and Latin" in base_active_mara[0]["summary"]

        # Undoing the newer manual world edit unlocks clean work-scoped Undo back to Mara A.
        assert app.state.host.vault.undo(scope=f"world:{world_a}")["ok"] is True
        clean_undo = client.post("/api/vault/undo", json={"work_id": book_a}, headers=hdr).json()
        assert clean_undo["ok"] is True
        b_restored = client.get(f"/api/vault/works/{book_a}").json()["bundle"]
        restored_base_mara = [
            e
            for e in b_restored["entries"]
            if e["name"] == "Mara" and e["status"] == "active" and e["valid_from"] == ""
        ]
        assert len(restored_base_mara) == 1 and "cannot read" in restored_base_mara[0]["summary"]

        # Work-scoped Redo conflict guard: newer manual entry blocks stale Redo from duplicating canon.
        assert (
            client.post(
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
                headers=hdr,
            ).status_code
            == 200
        )
        assert (
            client.post("/api/vault/undo", json={"work_id": book_a}, headers=hdr).json()["ok"]
            is True
        )
        assert (
            client.post(
                f"/api/vault/worlds/{world_a}/entries",
                json={
                    "truth_mode": "fictional_canon",
                    "entry_type": "character",
                    "name": "Elena",
                    "summary": "Elena C added manually.",
                },
                headers=hdr,
            ).status_code
            == 200
        )
        stale_redo = client.post("/api/vault/redo", json={"work_id": book_a}, headers=hdr).json()
        assert stale_redo["ok"] is False and "supersede" in stale_redo["message"].lower()
        b_elena = client.get(f"/api/vault/works/{book_a}").json()["bundle"]
        active_elena = [
            e for e in b_elena["entries"] if e["name"] == "Elena" and e["status"] == "active"
        ]
        assert len(active_elena) == 1 and "Elena C" in active_elena[0]["summary"]

        # Multi-proposal atomic batch with two successive updates to the same character undoes cleanly.
        assert (
            client.post(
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
                headers=hdr,
            ).status_code
            == 200
        )
        batch_undo = client.post("/api/vault/undo", json={"work_id": book_a}, headers=hdr).json()
        assert batch_undo["ok"] is True
        b_tomas = client.get(f"/api/vault/works/{book_a}").json()["bundle"]
        assert [e for e in b_tomas["entries"] if e["name"] == "Tomas"] == []
    finally:
        app.state.host.close()
