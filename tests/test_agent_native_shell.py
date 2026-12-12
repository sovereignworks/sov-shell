"""Tests for SOV-APPS v1.1 Agent-Native Shell layer (Command Bus, SSE, UI state, generic proposals, Vault->Codex)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sov_shell.web import create_app


def _boot_client(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    app = create_app(data_dir=tmp_path / "shell_data")
    client = TestClient(app, base_url="http://127.0.0.1")
    resp = client.get("/")
    assert resp.status_code == 200
    headers = {"X-Sov-Shell-Token": app.state.csrf_token}
    return client, headers


def test_generic_command_bus_dry_run_sse_and_ui_state(tmp_path: Path) -> None:
    client, hdr = _boot_client(tmp_path)
    with client:
        cmds = {c["name"] for c in client.get("/api/commands").json()["commands"]}
        assert {"codex.get_story", "cover.list_projects", "publish.stage_release"} <= cmds

        sid = client.app.state.host.default_story_id  # type: ignore[attr-defined]
        # Dry-run rejects wrong scope fail-closed (422).
        bad = client.post(
            "/api/commands/codex.update_story_meta",
            headers=hdr,
            json={
                "arguments": {"story_id": sid, "patch": {"genre": "Noir"}},
                "scope": f"book:{sid + 99}",
                "dry_run": True,
            },
        )
        assert bad.status_code == 422

        # Dry-run succeeds without mutating the story.
        dry = client.post(
            "/api/commands/codex.update_story_meta",
            headers=hdr,
            json={
                "arguments": {"story_id": sid, "patch": {"genre": "Noir"}},
                "scope": f"book:{sid}",
                "dry_run": True,
            },
        )
        assert dry.status_code == 200 and dry.json()["dry_run"] is True
        before = client.app.state.host.handlers["codex.get_story"]({"story_id": sid})  # type: ignore[attr-defined]
        assert before["genre"] != "Noir"

        # Real execution mutates and emits SSE command_executed event.
        live = client.post(
            "/api/commands/codex.update_story_meta",
            headers=hdr,
            json={
                "arguments": {"story_id": sid, "patch": {"genre": "Noir"}},
                "scope": f"book:{sid}",
            },
        )
        assert live.status_code == 200 and live.json()["ok"] is True

        # Shared UI state updates and emits ui_state_updated SSE event.
        ui = client.put(
            "/api/ui-state",
            headers=hdr,
            json={
                "active_work_id": "work_demo",
                "active_studio": "codex",
                "selected_section_id": "sec_1",
            },
        )
        assert ui.status_code == 200
        assert client.get("/api/ui-state").json()["ui_state"]["active_studio"] == "codex"

        sse = client.get("/api/events?since_seq=0&once=true")
        assert sse.status_code == 200
        assert "event: command_executed" in sse.text
        assert "event: ui_state_updated" in sse.text


def test_generic_command_proposal_and_vault_to_codex_roundtrip(tmp_path: Path) -> None:
    client, hdr = _boot_client(tmp_path)
    with client:
        # 1. Create a Vault Work with 2 acts, 2 drafted prose scenes, 1 planning-only note, bible entry, scrapbook item.
        created = client.post(
            "/api/vault/works",
            headers=hdr,
            json={"title": "Buffalo 1923", "doc_type": "novel", "premise": "Railroad mystery"},
        ).json()["bundle"]
        work_id = created["work"]["id"]
        world_id = created["work"]["world_id"]
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={
                "title": "Rail Yard Fog",
                "act_title": "Act I",
                "prose": "Lantern light glinted off the wet steel rails in Buffalo.",
                "pov": "Detective Miller",
                "location": "Central Terminal",
                "swain": {
                    "goal": "Find the witness",
                    "conflict": "Watchman blocks yard",
                    "disaster": "Witness vanishes",
                },
            },
        )
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={
                "title": "Act II Outline Note",
                "act_title": "Act II",
                "beat_goal": "Planning only",
                "prose": "",
            },
        )
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={
                "title": "Harbor Confrontation",
                "act_title": "Act II",
                "prose": "Cold wind swept off Lake Erie while the tugboat horn echoed.",
            },
        )
        client.post(
            f"/api/vault/worlds/{world_id}/entries",
            headers=hdr,
            json={
                "truth_mode": "fictional_canon",
                "entry_type": "character",
                "name": "Detective Miller",
                "summary": "WWI veteran",
            },
        )
        client.post(
            f"/api/vault/works/{work_id}/scrapbook",
            headers=hdr,
            json={"title": "Cut Warehouse Scene", "content": "Save for sequel"},
        )

        # 2. Generic kind='command' proposal executes cleanly via Proposal Card apply endpoint.
        sid = client.app.state.host.default_story_id  # type: ignore[attr-defined]
        prop_res = client.post(
            f"/api/vault/works/{work_id}/proposals/apply",
            headers=hdr,
            json={
                "proposals": [
                    {
                        "kind": "command",
                        "title": "Set Codex Subtitle",
                        "payload": {
                            "tool": "codex.update_story_meta",
                            "arguments": {
                                "story_id": sid,
                                "patch": {"subtitle": "A Saltmarsh Mystery"},
                            },
                            "scope": f"book:{sid}",
                        },
                    }
                ]
            },
        )
        assert prop_res.status_code == 200
        brief = client.app.state.host.handlers["codex.export_book_brief"]({"story_id": sid})[
            "brief"
        ]  # type: ignore[attr-defined]
        assert brief["subtitle"] == "A Saltmarsh Mystery"

        # 3. Round-trip import Vault -> Codex preserves prose, scenes, bible, and excludes planning note from manuscript.
        imp = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr)
        assert imp.status_code == 200
        body = imp.json()
        assert body["ok"] is True
        assert body["imported_scenes"] >= 3
        assert body["imported_entries"] >= 1
        assert body["word_count"] >= 20

        ms = client.app.state.host.handlers["codex.export_manuscript"](
            {"story_id": body["story_id"]}
        )  # type: ignore[attr-defined]
        joined = "\n".join(c["markdown"] for c in ms["chapters"])
        assert "Lantern light glinted off the wet steel rails" in joined
        assert "Cold wind swept off Lake Erie" in joined
        assert "Planning only" not in joined


def test_legacy_codex_sqlite_auto_upgrades_v1_1_columns(tmp_path: Path) -> None:
    import sqlite3

    ddir = tmp_path / "legacy_shell"
    ddir.mkdir()
    with sqlite3.connect(ddir / "codex.sqlite") as conn:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, display_name TEXT, created_at DATETIME);
            CREATE TABLE stories (id INTEGER PRIMARY KEY, owner_id INTEGER, doc_type TEXT DEFAULT 'novel', title TEXT, genre TEXT, target_word_count INTEGER, plot_casting_json TEXT DEFAULT '{}', outline_framework_json TEXT, framework TEXT DEFAULT 'custom', archived BOOLEAN DEFAULT 0, created_at DATETIME, updated_at DATETIME);
            CREATE TABLE acts (id INTEGER PRIMARY KEY, story_id INTEGER, title TEXT, act_kind TEXT, structural_role TEXT, description TEXT, target_pct FLOAT, target_word_count INTEGER, relative_time_label TEXT, position INTEGER);
            CREATE TABLE outline_subsections (id INTEGER PRIMARY KEY, act_id INTEGER, title TEXT, description TEXT, target_pct FLOAT, target_word_count INTEGER, position INTEGER);
            CREATE TABLE scenes (id INTEGER PRIMARY KEY, act_id INTEGER, story_id INTEGER, title TEXT, subsection_id INTEGER, target_word_count INTEGER, beat_target TEXT, position INTEGER, creation_key TEXT, status TEXT DEFAULT 'outlined', flashback BOOLEAN DEFAULT 0, day_number INTEGER, timeline_date TEXT, story_time_minutes INTEGER, duration_minutes INTEGER, viewpoint_character_id INTEGER, setting_location_id INTEGER, time_of_day TEXT, person TEXT, tense TEXT, target_emotion TEXT, viewpoint_name TEXT, setting_name TEXT, setting_notes TEXT, goal TEXT, conflict TEXT, disaster TEXT, sequel_emotion TEXT, sequel_thought TEXT, sequel_decision TEXT, sequel_action TEXT, beat_summary TEXT, notes TEXT, scene_prose_json TEXT DEFAULT '{"type":"doc","content":[{"type":"paragraph"}]}', sequel_prose_json TEXT DEFAULT '{"type":"doc","content":[{"type":"paragraph"}]}', word_count INTEGER DEFAULT 0, prose_version INTEGER DEFAULT 1);
            CREATE TABLE codex_entries (id INTEGER PRIMARY KEY, story_id INTEGER, truth_mode TEXT DEFAULT 'fictional_canon', entry_type TEXT, name TEXT, summary TEXT DEFAULT '', attributes_json TEXT DEFAULT '{}', sources_json TEXT DEFAULT '[]', timeline_date TEXT, tags_json TEXT DEFAULT '[]', created_at DATETIME, updated_at DATETIME);
            CREATE TABLE codex_changesets (id INTEGER PRIMARY KEY, changeset_id TEXT UNIQUE, story_id INTEGER, kind TEXT DEFAULT 'story_meta', actor TEXT DEFAULT 'user', tool_name TEXT DEFAULT '', summary TEXT DEFAULT '', status TEXT DEFAULT 'applied', old_values_json TEXT DEFAULT '{}', new_values_json TEXT DEFAULT '{}', created_at DATETIME, updated_at DATETIME);
            """
        )
    app = create_app(data_dir=ddir)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        sid = app.state.host.default_story_id
        story = app.state.host.handlers["codex.get_story"]({"story_id": sid})
        assert story["story_id"] == sid
        assert story["units"][0]["provenance"] == "author_stated"


def test_importer_acts_swain_exclusion_atomic_proposals_and_sse_coverage(tmp_path: Path) -> None:
    from codex_app.db import Scene

    client, hdr = _boot_client(tmp_path)
    with client:
        created = client.post(
            "/api/vault/works",
            headers=hdr,
            json={"title": "Fidelity Book", "doc_type": "novel"},
        ).json()["bundle"]
        work_id = created["work"]["id"]
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={
                "title": "Opening Beat",
                "act_title": "Act I",
                "prose": "Visible chapter one prose.",
                "swain": {
                    "goal": "G",
                    "conflict": "C",
                    "disaster": "D",
                    "emotion": "Dread",
                    "thought": "Why?",
                    "decision": "Flee",
                    "action_to_new_goal": "Board train",
                    "day_number": "3",
                },
            },
        )
        client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={
                "title": "Excluded Beat",
                "act_title": "Act II",
                "prose": "Excluded words must not appear.",
                "include_in_edition": False,
            },
        )
        imp = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr)
        assert imp.status_code == 200
        story_id = imp.json()["story_id"]

        # 1. Exact act titles preserved with zero stray template acts ('Setup'/'Confrontation'/'Resolution').
        story = client.app.state.host.handlers["codex.get_story"]({"story_id": story_id})  # type: ignore[attr-defined]
        assert [s["title"] for s in story["sections"]] == ["Act I", "Act II"]

        # 2. Swain sequel fields + day_number preserved in Codex DB.
        with client.app.state.host.codex_sf() as s:  # type: ignore[attr-defined]
            sc = s.query(Scene).filter_by(story_id=story_id, title="Opening Beat").one()
            assert sc.sequel_emotion == "Dread"
            assert sc.sequel_thought == "Why?"
            assert sc.sequel_decision == "Flee"
            assert sc.sequel_action == "Board train"
            assert sc.day_number == 3

        # 3. include_in_edition=False preserved and excluded from manuscript export.
        ms = client.app.state.host.handlers["codex.export_manuscript"]({"story_id": story_id})  # type: ignore[attr-defined]
        assert [c["title"] for c in ms["chapters"]] == ["Opening Beat"]
        assert any(e["title"] == "Excluded Beat" for e in ms["excluded_scenes"])

        # 4. Atomic mixed proposal batch: invalid Vault proposal prevents external command from committing.
        default_sid = client.app.state.host.default_story_id  # type: ignore[attr-defined]
        before_genre = client.app.state.host.handlers["codex.get_story"]({"story_id": default_sid})[
            "genre"
        ]  # type: ignore[attr-defined]
        bad_batch = client.post(
            f"/api/vault/works/{work_id}/proposals/apply",
            headers=hdr,
            json={
                "proposals": [
                    {
                        "kind": "command",
                        "title": "Change Genre",
                        "payload": {
                            "tool": "codex.update_story_meta",
                            "arguments": {
                                "story_id": default_sid,
                                "patch": {"genre": "MustNotCommit"},
                            },
                            "scope": f"book:{default_sid}",
                        },
                    },
                    {"kind": "swain_backfill", "title": "Broken Backfill", "payload": {}},
                ]
            },
        )
        assert bad_batch.status_code == 422
        assert (
            client.app.state.host.handlers["codex.get_story"]({"story_id": default_sid})["genre"]
            == before_genre
        )  # type: ignore[attr-defined]

        # 4b. Failed multi-command batch compensates non-Codex cover.create_project cleanly.
        before_covers = len(client.app.state.host.cover_store.list_projects())  # type: ignore[attr-defined]
        bad_multi = client.post(
            f"/api/vault/works/{work_id}/proposals/apply",
            headers=hdr,
            json={
                "proposals": [
                    {
                        "kind": "command",
                        "title": "Create Cover",
                        "payload": {
                            "tool": "cover.create_project",
                            "arguments": {
                                "brief": {"title": "Saltmarsh", "author": "Ken", "genre": "Mystery"}
                            },
                            "scope": "cover:new",
                        },
                    },
                    {
                        "kind": "command",
                        "title": "Invalid Codex Patch",
                        "payload": {
                            "tool": "codex.update_story_meta",
                            "arguments": {"story_id": default_sid, "patch": {"invalid_field": "x"}},
                            "scope": f"book:{default_sid}",
                        },
                    },
                ]
            },
        )
        assert bad_multi.status_code == 422
        assert len(client.app.state.host.cover_store.list_projects()) == before_covers  # type: ignore[attr-defined]

        # 4c. Read-only cover.get_project in a failed batch NEVER undoes a pre-existing Cover project!
        created_cov = client.app.state.host.call_tool(  # type: ignore[attr-defined]
            "cover.create_project",
            {"brief": {"title": "PreExisting", "author": "Ken", "genre": "Mystery"}},
            scope="cover:new",
        )
        existing_pid = created_cov["result"]["project"]["project_id"]
        bad_ro = client.post(
            f"/api/vault/works/{work_id}/proposals/apply",
            headers=hdr,
            json={
                "proposals": [
                    {
                        "kind": "command",
                        "title": "Read Cover",
                        "payload": {
                            "tool": "cover.get_project",
                            "arguments": {"project_id": existing_pid},
                            "scope": f"cover:{existing_pid}",
                        },
                    },
                    {
                        "kind": "command",
                        "title": "Invalid Codex Patch",
                        "payload": {
                            "tool": "codex.update_story_meta",
                            "arguments": {"story_id": default_sid, "patch": {"invalid_field": "x"}},
                            "scope": f"book:{default_sid}",
                        },
                    },
                ]
            },
        )
        assert bad_ro.status_code == 422
        assert any(
            p["project_id"] == existing_pid
            for p in client.app.state.host.cover_store.list_projects()
        )  # type: ignore[attr-defined]

        # 5. Live SSE captures mutations performed via /api/tool and Story Coach command proposals.
        sse0 = client.get("/api/events?since_seq=0&once=true").text
        max_id = max(
            [int(ln.split(":", 1)[1].strip()) for ln in sse0.splitlines() if ln.startswith("id:")]
            or [0]
        )
        ok_prop = client.post(
            f"/api/vault/works/{work_id}/proposals/apply",
            headers=hdr,
            json={
                "proposals": [
                    {
                        "kind": "command",
                        "title": "Set Genre",
                        "payload": {
                            "tool": "codex.update_story_meta",
                            "arguments": {
                                "story_id": default_sid,
                                "patch": {"genre": "Historical Noir"},
                            },
                            "scope": f"book:{default_sid}",
                        },
                    }
                ]
            },
        )
        assert ok_prop.status_code == 200
        sse1 = client.get("/api/events?once=true", headers={"Last-Event-ID": str(max_id)})
        assert sse1.status_code == 200
        assert "event: command_executed" in sse1.text
        assert "codex.update_story_meta" in sse1.text


def test_shell_ui_exposes_agent_native_controls_and_edition_toggle(tmp_path: Path) -> None:
    """Verify Shell HTML wires SSE Live Sync, /api/ui-state, include_in_edition, and Codex Selective Undo."""
    import re
    import shutil
    import subprocess

    client, hdr = _boot_client(tmp_path)
    with client:
        html = client.get("/").text
        for marker in (
            'id="liveSyncPill"',
            'new EventSource("/api/events")',
            'apiMut("PUT", "/api/ui-state"',
            'id="swIncludeEdition"',
            "include_in_edition",
            'id="btnCodexSyncModal"',
            "/export-to-codex",
            '"codex.selective_undo"',
            'id="externalUpdateBanner"',
            "diff-grid",
        ):
            assert marker in html, f"missing expected UI marker: {marker}"

        if shutil.which("node"):
            scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
            assert scripts, "expected inline script block"
            proc = subprocess.run(
                ["node", "--check"],
                input=scripts[-1],
                text=True,
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, f"JS syntax error: {proc.stderr}"

        work_id = client.get("/api/vault/home").json()["works"][0]["id"]
        sec = client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={"title": "Research Note", "prose": "Internal planning note."},
        ).json()["section"]
        patched = client.patch(
            f"/api/vault/sections/{sec['id']}",
            headers=hdr,
            json={"patch": {"include_in_edition": False}},
        )
        assert patched.status_code == 200
        updated = next(s for s in patched.json()["bundle"]["sections"] if s["id"] == sec["id"])
        assert updated["include_in_edition"] in (0, False)
