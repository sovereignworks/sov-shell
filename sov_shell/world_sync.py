"""Layered Shared-World Canon Tiers and Bidirectional Codex -> Vault Sync for SovereignWorks Shell."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from fastapi import Cookie, FastAPI, Header
from pydantic import BaseModel, ConfigDict, Field

from sov_shell.vault_schema import decode_row, now_iso

if TYPE_CHECKING:
    from sov_shell.agent_native import ShellEventBus
    from sov_shell.host import MegaAppHost
    from sov_shell.vault import UnifiedVault

CANON_TIERS = frozenset({"primary", "secondary", "apocrypha"})


class CanonTierBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    canon_tier: Literal["primary", "secondary", "apocrypha"] = "secondary"
    contributed_by: str = Field(default="", max_length=120)
    overrides_entry_id: str = Field(default="", max_length=80)


class SyncFromCodexBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    story_id: int = Field(ge=1)


def set_vault_entry_canon_tier(
    vault: UnifiedVault,
    entry_id: str,
    *,
    canon_tier: str,
    contributed_by: str = "",
    overrides_entry_id: str = "",
) -> dict[str, Any]:
    if canon_tier not in CANON_TIERS:
        raise ValueError(f"Unsupported canon_tier: {canon_tier!r}")
    with vault._lock:
        before = vault._raw_row("world_entries", entry_id)
        if not before:
            raise KeyError(f"entry_not_found:{entry_id}")
        ts = now_iso()
        contrib = contributed_by.strip() or str(before.get("contributed_by") or "")
        ov_id = overrides_entry_id.strip() or str(before.get("overrides_entry_id") or "")
        if canon_tier == "primary":
            ov_id = ""
        vault._conn.execute(
            "UPDATE world_entries SET canon_tier=?, contributed_by=?, overrides_entry_id=?, updated_at=? WHERE id=?",
            (canon_tier, contrib[:120], ov_id[:80], ts, entry_id),
        )
        vault._record_undo(
            f"world:{before['world_id']}",
            f"Set canon tier of '{before['name']}' to {canon_tier}",
            "world_entries",
            entry_id,
            before,
            vault._raw_row("world_entries", entry_id),
        )
        vault._commit()
        row = vault._conn.execute("SELECT * FROM world_entries WHERE id=?", (entry_id,)).fetchone()
        return decode_row(row) or {}


def sync_codex_story_to_vault(host: MegaAppHost, work_id: str, story_id: int) -> dict[str, Any]:
    """Pull scenes and drafted prose from a Codex Story back into a Vault Work."""
    from codex_app.db import Act, Scene
    from codex_app.domain.tiptap import read_document
    from codex_app.services.changesets import require_active_story
    from sqlalchemy import select

    bundle = host.vault.get_work_bundle(work_id)
    by_codex_id = {
        int(sec["codex_scene_id"]): sec
        for sec in bundle.get("sections") or []
        if sec.get("codex_scene_id") is not None
    }
    with host.codex_sf() as session:
        require_active_story(session, int(story_id), owner_id=host.owner_id, for_update=False)
        acts = {
            a.id: a.title for a in session.scalars(select(Act).where(Act.story_id == int(story_id)))
        }
        scenes = list(
            session.scalars(
                select(Scene)
                .where(Scene.story_id == int(story_id))
                .order_by(Scene.act_id.asc(), Scene.position.asc())
            )
        )
        pulled = [
            {
                "codex_scene_id": int(sc.id),
                "title": sc.title,
                "act_title": acts.get(sc.act_id, "Act I") if sc.act_id is not None else "Act I",
                "prose": read_document(sc.scene_prose_json).text,
                "beat_goal": sc.beat_summary or "",
                "pov": sc.viewpoint_name or "",
                "location": sc.setting_name or "",
                "timeline_date": sc.timeline_date or "",
                "include_in_edition": bool(sc.include_in_edition),
            }
            for sc in scenes
        ]

    updated, created = 0, 0
    for item in pulled:
        sc_id = int(item.pop("codex_scene_id"))
        if sc_id in by_codex_id:
            host.vault.update_section(by_codex_id[sc_id]["id"], item)
            updated += 1
        else:
            new_sec = host.vault.add_section(work_id, **item)
            with host.vault._lock:
                host.vault._conn.execute(
                    "UPDATE sections SET codex_scene_id=? WHERE id=?", (sc_id, new_sec["id"])
                )
                host.vault._commit()
            created += 1
    return {
        "ok": True,
        "work_id": work_id,
        "story_id": int(story_id),
        "updated_scenes": updated,
        "created_scenes": created,
        "bundle": host.vault.get_work_bundle(work_id),
    }


def register_world_sync_routes(
    app: FastAPI,
    host: MegaAppHost,
    bus: ShellEventBus,
    *,
    check_mutation: Any,
    run_or_http: Any,
) -> None:
    @app.post("/api/vault/entries/{entry_id}/canon-tier")
    def set_entry_tier_route(
        entry_id: str,
        body: CanonTierBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        entry = run_or_http(
            lambda: set_vault_entry_canon_tier(
                host.vault,
                entry_id,
                canon_tier=body.canon_tier,
                contributed_by=body.contributed_by,
                overrides_entry_id=body.overrides_entry_id,
            )
        )
        bus.publish(
            "command_executed",
            command="vault.set_entry_canon_tier",
            scope=f"world:{entry.get('world_id', '')}",
            detail={"entry_id": entry_id, "canon_tier": body.canon_tier},
        )
        return {"ok": True, "entry": entry}

    @app.post("/api/vault/works/{work_id}/sync-from-codex")
    def sync_from_codex_route(
        work_id: str,
        body: SyncFromCodexBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        res = run_or_http(lambda: sync_codex_story_to_vault(host, work_id, body.story_id))
        bus.publish(
            "vault_synced_from_codex",
            command="shell.sync_from_codex",
            scope=f"work:{work_id}",
            detail={"story_id": body.story_id, "updated": res["updated_scenes"]},
        )
        return res
