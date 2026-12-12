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
