"""Cross-repo Agent-Native parity, world-scope isolation, canon tiering, and Codex->Vault pull tests."""

from __future__ import annotations

from pathlib import Path

from codex_app.services.command_bus import COMMANDS as CODEX_COMMANDS
from fastapi.testclient import TestClient

from sov_shell.web import create_app


def _boot(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    app = create_app(data_dir=tmp_path / "shell_v3_data")
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200
    return client, {"X-Sov-Shell-Token": app.state.csrf_token}


_REQUIRED_WORLD_COMMANDS = frozenset(
    {
        "codex.list_worlds",
        "codex.create_world",
        "codex.create_series",
        "codex.attach_story_to_world",
        "codex.list_world_entries",
        "codex.get_story_world_bible",
        "codex.upsert_world_entry",
        "codex.promote_world_entry",
    }
)


def test_codex_command_bus_and_shell_host_full_parity(tmp_path: Path) -> None:
    """Every Codex Command Bus command (35+ including Shared World) is wired into Shell host, pack, and policy."""
    client, _ = _boot(tmp_path)
    with client:
        host = client.app.state.host  # type: ignore[attr-defined]
        expected = set(CODEX_COMMANDS)
        assert expected >= _REQUIRED_WORLD_COMMANDS, (
            f"Stale Codex command registry missing world commands: {_REQUIRED_WORLD_COMMANDS - expected}"
        )
        assert len(expected) >= 35
        api_cmds = {c["name"] for c in client.get("/api/commands").json()["commands"]}
        assert expected <= set(host.handlers), f"Missing handlers: {expected - set(host.handlers)}"
        assert expected <= set(host.pack.tools), (
            f"Missing pack tools: {expected - set(host.pack.tools)}"
        )
        assert expected <= set(host.pack.policy.rules), (
            f"Missing policy rules: {expected - set(host.pack.policy.rules)}"
        )
        assert expected <= api_cmds, f"Missing /api/commands: {expected - api_cmds}"


def test_world_scope_isolation_canon_tiers_and_bidirectional_codex_sync(tmp_path: Path) -> None:
    """Verify world:<id> scope checks, Vault canon tier promotion, and Codex->Vault bidirectional sync."""
    client, hdr = _boot(tmp_path)
    with client:
        # 1. Create a Codex Shared World via Shell Command Bus and verify fail-closed world:<id> scope.
        cw = client.post(
            "/api/commands/codex.create_world",
            headers=hdr,
            json={"arguments": {"name": "Medias", "primary_author": "Ken Cromwell"}, "scope": ""},
        )
        assert cw.status_code == 200 and cw.json()["ok"] is True
        world_id = cw.json()["gateway"]["result"]["world_id"]

        bad_scope = client.post(
            "/api/commands/codex.upsert_world_entry",
            headers=hdr,
            json={
                "arguments": {"world_id": world_id, "name": "Citadel", "entry_type": "location"},
                "scope": f"world:{world_id + 99}",
            },
        )
        assert bad_scope.status_code == 422

        good_entry = client.post(
            "/api/commands/codex.upsert_world_entry",
            headers=hdr,
            json={
                "arguments": {
                    "world_id": world_id,
                    "name": "Citadel of Medias",
                    "entry_type": "location",
                    "summary": "Core fortress.",
                    "canon_tier": "primary",
                },
                "scope": f"world:{world_id}",
            },
        )
        assert good_entry.status_code == 200 and good_entry.json()["ok"] is True

        # 2. Vault Story Bible canon tiering: tag secondary guest entry, then promote to primary.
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

        # 3. Bidirectional sync: export Vault -> Codex, mutate via external Codex command, pull back into Vault.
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

        # 4. Same-titled scene in a different act never overwrites the existing Act II section ID or prose.
        act2_sec = client.post(
            f"/api/vault/works/{work_id}/sections",
            headers=hdr,
            json={"title": "Same", "act_title": "Act II", "prose": "Original Act II prose."},
        ).json()["section"]
        exp2 = client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr).json()
        sid2 = exp2["story_id"]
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
        assert by_id[act2_sec["id"]]["act_title"] == "Act II"
        assert by_id[act2_sec["id"]]["prose"] == "Original Act II prose."
