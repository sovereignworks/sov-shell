"""World-scope isolation, legacy Codex schema upgrade, Vault canon tiering, and identity-safe Codex->Vault pull tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from codex_app.db import make_engine
from fastapi.testclient import TestClient

from sov_shell.agent_native import ensure_codex_v1_1_columns
from sov_shell.plugins import ScopeRegistry
from sov_shell.web import create_app


def _boot(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    app = create_app(data_dir=tmp_path / "shell_v3_data")
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200
    return client, {"X-Sov-Shell-Token": app.state.csrf_token}


def test_world_scopes_and_legacy_codex_stories_upgrade(tmp_path: Path) -> None:
    """Verify fail-closed world:<id> ScopeRegistry rules and forward-compatible legacy codex.sqlite stories upgrade."""
    # 1. Fail-closed world:<id> scope validation.
    scopes = ScopeRegistry()
    scopes.validate_call("codex.list_worlds", {}, "")
    scopes.validate_call("codex.create_world", {"name": "Medias"}, "")
    scopes.validate_call("codex.upsert_world_entry", {"world_id": 7}, "world:7")
    scopes.validate_call("codex.upsert_world_entry", {"world_id": 7}, "codex:world:7")
    with pytest.raises(ValueError, match="requires matching world:"):
        scopes.validate_call("codex.upsert_world_entry", {"world_id": 7}, "world:99")

    # 2. Legacy codex.sqlite stories table (without Shared World columns) auto-upgrades cleanly.
    legacy_db = tmp_path / "legacy_codex.sqlite"
    con = sqlite3.connect(legacy_db)
    con.execute("CREATE TABLE stories (id INTEGER PRIMARY KEY, title TEXT)")
    con.commit()
    con.close()
    eng = make_engine(f"sqlite:///{legacy_db}")
    try:
        ensure_codex_v1_1_columns(eng)
        with eng.connect() as conn:
            cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(stories)").fetchall()}
        assert {"world_id", "series_id", "canon_tier", "series_order"} <= cols
    finally:
        eng.dispose()


def test_vault_canon_tiering_and_identity_safe_codex_pull(tmp_path: Path) -> None:
    """Verify Vault canon tiering/promotion and codex_scene_id-anchored bidirectional Codex->Vault pull."""
    client, hdr = _boot(tmp_path)
    with client:
        # 1. Vault Story Bible canon tiering: tag secondary guest entry, then promote to primary.
        home = client.get("/api/vault/home").json()
        work_id = home["works"][0]["id"]
        world_vault_id = client.get(f"/api/vault/works/{work_id}").json()["bundle"]["work"][
            "world_id"
        ]
        ent = client.post(
            f"/api/vault/worlds/{world_vault_id}/entries",
            headers=hdr,
            json={
                "truth_mode": "fictional_canon",
                "entry_type": "character",
                "name": "Brother Anselm",
                "summary": "Guest archivist.",
            },
        ).json()["entry"]
        sec_res = client.post(
            f"/api/vault/entries/{ent['id']}/canon-tier",
            headers=hdr,
            json={"canon_tier": "secondary", "contributed_by": "Mark Cromwell"},
        )
        assert sec_res.status_code == 200
        assert sec_res.json()["entry"]["canon_tier"] == "secondary"
        assert sec_res.json()["entry"]["contributed_by"] == "Mark Cromwell"

        prom_res = client.post(
            f"/api/vault/entries/{ent['id']}/canon-tier",
            headers=hdr,
            json={"canon_tier": "primary"},
        )
        assert prom_res.status_code == 200
        assert prom_res.json()["entry"]["canon_tier"] == "primary"

        # 2. Bidirectional sync: export Vault -> Codex, add & draft a scene in Codex, pull back into Vault.
        exp = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr)
        assert exp.status_code == 200
        story_id = exp.json()["story_id"]

        added = client.post(
            "/api/commands/codex.add_unit",
            headers=hdr,
            json={
                "arguments": {
                    "story_id": story_id,
                    "title": "External Agent Epilogue",
                    "beat_summary": "Added via MCP",
                },
                "scope": f"book:{story_id}",
            },
        )
        assert added.status_code == 200 and added.json()["ok"] is True
        unit_id = added.json()["gateway"]["result"]["unit_id"]

        wrote = client.post(
            "/api/commands/codex.write_unit_prose",
            headers=hdr,
            json={
                "arguments": {
                    "story_id": story_id,
                    "unit_id": unit_id,
                    "prose_text": "Lantern light swept the cold stone steps.",
                },
                "scope": f"book:{story_id}",
            },
        )
        assert wrote.status_code == 200 and wrote.json()["ok"] is True

        missing_pull = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": 999999}
        )
        assert missing_pull.status_code == 404

        pulled = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": story_id}
        )
        assert pulled.status_code == 200
        assert pulled.json()["created_scenes"] == 1
        secs = {s["title"]: s for s in pulled.json()["bundle"]["sections"]}
        assert (
            "Lantern light swept the cold stone steps." in secs["External Agent Epilogue"]["prose"]
        )

        # 3. Same-titled unassigned scene in Act I NEVER overwrites existing Act I section ID or prose!
        act1_sec = client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={"title": "Same", "act_title": "Act I", "prose": "Original Act I prose."},
        ).json()["section"]
        sid2 = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr).json()[
            "story_id"
        ]
        assert (
            client.post(
                "/api/commands/codex.add_unit",
                headers=hdr,
                json={"arguments": {"story_id": sid2, "title": "Same"}, "scope": f"book:{sid2}"},
            ).status_code
            == 200
        )
        pulled2 = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": sid2}
        )
        assert pulled2.status_code == 200
        by_id = {s["id"]: s for s in pulled2.json()["bundle"]["sections"]}
        assert by_id[act1_sec["id"]]["act_title"] == "Act I"
        assert by_id[act1_sec["id"]]["prose"] == "Original Act I prose."
        same_secs = [s for s in pulled2.json()["bundle"]["sections"] if s["title"] == "Same"]
        assert len(same_secs) == 2

        # Pulling a second time is truly idempotent: 0 created, 0 updated, and redo history preserved!
        assert client.post("/api/vault/undo", headers=hdr, json={"work_id": work_id}).json()["ok"]
        assert client.post("/api/vault/redo", headers=hdr, json={"work_id": work_id}).json()["ok"]
        # After undo+redo of the imported scene, pulling again does NOT duplicate it.
        pulled3 = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": sid2}
        )
        assert pulled3.status_code == 200
        assert pulled3.json()["created_scenes"] == 0 and pulled3.json()["updated_scenes"] == 0

        # Exporting twice and pulling the FIRST story does NOT duplicate scenes either.
        sid_first = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr).json()[
            "story_id"
        ]
        _sid_second = client.post(
            f"/api/vault/works/{work_id}/export-to-codex", headers=hdr
        ).json()["story_id"]
        pull_first = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex",
            headers=hdr,
            json={"story_id": sid_first},
        )
        assert pull_first.status_code == 200
        assert pull_first.json()["created_scenes"] == 0 and pull_first.json()["updated_scenes"] == 0

        # Unchanged pull preserves existing redo stack (does not append spurious undo records).
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={"title": "Local Draft Only", "prose": "Not in sid_first."},
        )
        assert client.post("/api/vault/undo", headers=hdr, json={"work_id": work_id}).json()["ok"]
        assert client.get(f"/api/vault/works/{work_id}").json()["bundle"]["redo_available"] == 1
        pull_noop = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex",
            headers=hdr,
            json={"story_id": sid_first},
        )
        assert pull_noop.status_code == 200
        assert pull_noop.json()["created_scenes"] == 0 and pull_noop.json()["updated_scenes"] == 0
        assert client.get(f"/api/vault/works/{work_id}").json()["bundle"]["redo_available"] == 1

        # Pulling the same Codex story into TWO distinct Vault works isolates mappings by work_id.
        work_b = client.post(
            "/api/vault/works",
            headers=hdr,
            json={"title": "Alternate Draft B", "doc_type": "short_story"},
        ).json()["bundle"]["work"]["id"]
        a_before = len(client.get(f"/api/vault/works/{work_id}").json()["bundle"]["sections"])
        p_a1 = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": sid_first}
        ).json()
        p_b1 = client.post(
            f"/api/vault/works/{work_b}/sync-from-codex", headers=hdr, json={"story_id": sid_first}
        ).json()
        p_a2 = client.post(
            f"/api/vault/works/{work_id}/sync-from-codex", headers=hdr, json={"story_id": sid_first}
        ).json()
        p_b2 = client.post(
            f"/api/vault/works/{work_b}/sync-from-codex", headers=hdr, json={"story_id": sid_first}
        ).json()
        assert p_a1["created_scenes"] == 0
        assert p_b1["created_scenes"] == a_before
        assert p_a2["created_scenes"] == 0 and p_b2["created_scenes"] == 0
        assert len(p_a2["bundle"]["sections"]) == a_before
        assert len(p_b2["bundle"]["sections"]) == a_before


def test_writer_prose_merge_and_ui_save_serialization() -> None:
    import pytest

    from sov_shell.world_sync import merge_pulled_prose, prose_stamp

    base = prose_stamp("Agent draft.")
    assert merge_pulled_prose("Agent draft. Human line.", "Original prose.", base) == (
        "Original prose. Human line."
    )
    assert merge_pulled_prose("Agent draft.", "Original prose.", base) == "Original prose."
    assert merge_pulled_prose("Human rewrite.", "Agent draft.", base) == "Human rewrite."
    with pytest.raises(ValueError, match="Pull paused"):
        merge_pulled_prose("Unrelated edit.", "Original prose.", base)
    html = (Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert "async function flushSection(" in html
    assert "function renderSectionOutline(" in html
    assert "const cardSave = { revision: 0, pending: null };" in html
    assert "const proseSave = { revision: 0, pending: null };" in html
