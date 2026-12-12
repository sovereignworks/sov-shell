"""Strict 35-command Shared World parity & end-to-end HTTP scope-isolation tests."""

from __future__ import annotations

from pathlib import Path

from codex_app.services.command_bus import COMMANDS
from fastapi.testclient import TestClient

from sov_shell.host import MegaAppHost
from sov_shell.web import create_app

_WORLD_COMMANDS = frozenset(
    {
        "codex.list_worlds",
        "codex.create_world",
        "codex.create_series",
        "codex.attach_story_to_world",
        "codex.list_world_entries",
        "codex.upsert_world_entry",
        "codex.promote_world_entry",
        "codex.get_story_world_bible",
    }
)


def _boot(tmp_path: Path) -> tuple[TestClient, dict[str, str], MegaAppHost]:
    app = create_app(data_dir=tmp_path / "shell_parity_data")
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/").status_code == 200
    return client, {"X-Sov-Shell-Token": app.state.csrf_token}, app.state.host


def _cmd(
    client: TestClient, hdr: dict[str, str], name: str, arguments: dict[str, object], scope: str
) -> dict[str, object]:
    res = client.post(
        f"/api/commands/{name}", headers=hdr, json={"arguments": arguments, "scope": scope}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True, body
    return dict(body["gateway"]["result"])


def test_shared_world_35_command_parity_and_http_lifecycle(tmp_path: Path) -> None:
    """Assert strict 35-command parity across handlers, tools, policy, and HTTP /api/commands plus fail-closed scopes."""
    codex_cmds = set(COMMANDS)
    assert len(codex_cmds) == 35
    assert codex_cmds >= _WORLD_COMMANDS

    client, hdr, host = _boot(tmp_path)
    with client:
        # 1. Verify strict parity for ALL 35 Codex commands across handlers, pack tools, policy rules, and /api/commands.
        codex_handlers = {c for c in host.handlers if c.startswith("codex.")}
        codex_tools = {c for c in host.pack.tools if c.startswith("codex.")}
        codex_policies = {c for c in host.pack.policy.rules if c.startswith("codex.")}
        api_codex_cmds = {
            c["name"]
            for c in client.get("/api/commands").json()["commands"]
            if c["name"].startswith("codex.")
        }
        assert codex_handlers == codex_cmds
        assert codex_tools == codex_cmds
        assert codex_policies == codex_cmds
        assert api_codex_cmds == codex_cmds

        # 2. Create Shared World + Series, verify mismatched world:<id> scope fails closed.
        world = _cmd(
            client,
            hdr,
            "codex.create_world",
            {
                "name": "New Paladin Order",
                "primary_author": "Ken Cromwell",
                "description": "Shared fantasy universe of Medias.",
            },
            "",
        )
        wid = int(str(world["world_id"]))

        bad_scope = client.post(
            "/api/commands/codex.upsert_world_entry",
            headers=hdr,
            json={
                "arguments": {
                    "world_id": wid,
                    "entry_type": "location",
                    "name": "Wrong Scope",
                    "summary": "Must be rejected.",
                },
                "scope": f"world:{wid + 999}",
            },
        )
        assert bad_scope.status_code in (400, 403, 422)

        series = _cmd(
            client,
            hdr,
            "codex.create_series",
            {"world_id": wid, "title": "The New Paladin Order"},
            f"world:{wid}",
        )
        assert int(str(series["world_id"])) == wid

        # 3. Primary Canon entry + Secondary short story + guest contribution + non-destructive overlay.
        prim = _cmd(
            client,
            hdr,
            "codex.upsert_world_entry",
            {
                "world_id": wid,
                "entry_type": "faction",
                "name": "The Paladin Order",
                "summary": "Primary canon oath of Medias.",
                "canon_tier": "primary",
                "contributed_by": "Ken Cromwell",
            },
            f"world:{wid}",
        )
        prim_id = int(str(prim["entry_id"]))

        work_id = client.post(
            "/api/vault/works",
            headers=hdr,
            json={"title": "Midnight at the Abbey", "doc_type": "short_story"},
        ).json()["bundle"]["work"]["id"]
        sid = int(
            client.post(f"/api/vault/works/{work_id}/export-to-codex", headers=hdr).json()[
                "story_id"
            ]
        )
        attached = _cmd(
            client,
            hdr,
            "codex.attach_story_to_world",
            {"story_id": sid, "world_id": wid, "canon_tier": "secondary"},
            f"book:{sid}",
        )
        assert attached["canon_tier"] == "secondary"

        guest_char = _cmd(
            client,
            hdr,
            "codex.upsert_world_entry",
            {
                "world_id": wid,
                "entry_type": "character",
                "name": "Brother Aldric",
                "summary": "Wandering archivist from Mark's short story.",
                "canon_tier": "secondary",
                "contributed_by": "Mark Cromwell",
                "origin_story_id": sid,
            },
            f"world:{wid}",
        )
        guest_id = int(str(guest_char["entry_id"]))
        assert guest_char["canon_tier"] == "secondary"

        _cmd(
            client,
            hdr,
            "codex.upsert_world_entry",
            {
                "world_id": wid,
                "entry_type": "faction",
                "name": "The Paladin Order",
                "summary": "Abbey local rumor about the Order.",
                "canon_tier": "secondary",
                "contributed_by": "Mark Cromwell",
                "origin_story_id": sid,
                "overrides_entry_id": prim_id,
            },
            f"world:{wid}",
        )

        # Effective Story Bible applies the non-destructive overlay while Primary Canon stays untouched.
        bible = _cmd(client, hdr, "codex.get_story_world_bible", {"story_id": sid}, f"book:{sid}")
        eff = {e["name"]: e for e in bible["effective_entries"]}  # type: ignore[index]
        assert eff["The Paladin Order"]["summary"] == "Abbey local rumor about the Order."
        assert eff["Brother Aldric"]["canon_tier"] == "secondary"

        # 4. Steward promotes Mark's Secondary character to Primary Canon; list_world_entries confirms both.
        promoted = _cmd(
            client,
            hdr,
            "codex.promote_world_entry",
            {"world_id": wid, "entry_id": guest_id, "target_tier": "primary"},
            f"world:{wid}",
        )
        assert promoted["entry"]["canon_tier"] == "primary"  # type: ignore[index]

        listed = _cmd(client, hdr, "codex.list_world_entries", {"world_id": wid}, f"world:{wid}")
        by_id = {int(e["entry_id"]): e for e in listed["entries"]}  # type: ignore[index]
        assert by_id[guest_id]["canon_tier"] == "primary"
        assert by_id[prim_id]["summary"] == "Primary canon oath of Medias."
