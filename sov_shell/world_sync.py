"""Layered Shared-World Canon Tiers and Bidirectional Codex -> Vault Sync for SovereignWorks Shell."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Cookie, FastAPI, Header
from pydantic import BaseModel, ConfigDict, Field

from sov_shell.vault_schema import TRUTH_MODES, decode_row, now_iso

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


def _is_active_entry(row: dict[str, Any] | None) -> bool:
    return bool(row and not row.get("archived") and (row.get("status") or "active") == "active")


def world_undo_conflict(vault: UnifiedVault, ops: list[dict[str, Any]], is_undo: bool) -> bool:
    """Return True if replaying world_entries ops clashes with newer edits or duplicates an active fact."""
    w_ops = [o for o in ops if o["table"] == "world_entries"]
    exp_k, tgt_k = ("after", "before") if is_undo else ("before", "after")
    expected = {str(o["row_id"]): o[exp_k] for o in (w_ops if is_undo else reversed(w_ops))}
    target = {str(o["row_id"]): o[tgt_k] for o in (reversed(w_ops) if is_undo else w_ops)}
    if any(vault._raw_row("world_entries", rid) != exp for rid, exp in expected.items()):
        return True
    return any(
        (cid := str(r["id"])) != rid and (cid not in target or _is_active_entry(target[cid]))
        for rid, st in target.items()
        if _is_active_entry(st)
        for r in vault._conn.execute(
            "SELECT id FROM world_entries WHERE world_id=? AND archived=0 AND status='active' "
            "AND lower(entry_type)=lower(?) AND lower(name)=lower(?) AND valid_from=?",
            (st["world_id"], st["entry_type"], st["name"], st.get("valid_from") or ""),
        ).fetchall()
    )


def insert_world_entry(
    vault: UnifiedVault,
    world_id: str,
    *,
    truth_mode: str,
    entry_type: str,
    name: str,
    summary: str = "",
    timeline_date: str = "",
    sources: list[str] | None = None,
    status: str = "active",
    valid_from: str = "",
    valid_until: str = "",
) -> dict[str, Any]:
    """Insert a world_entry, atomically superseding prior active entries with matching (type, name, valid_from)."""
    mode, st = (
        truth_mode if truth_mode in TRUTH_MODES else "fictional_canon",
        status if status in ("active", "superseded", "rejected") else "active",
    )
    et, nm, vf, vu, eid, ts = (
        entry_type.strip() or "fact",
        name.strip(),
        valid_from.strip(),
        valid_until.strip(),
        f"ent_{uuid.uuid4().hex[:8]}",
        now_iso(),
    )
    with vault._lock:
        if not vault._raw_row("worlds", world_id):
            raise KeyError(f"world_not_found:{world_id}")
        ops: list[dict[str, Any]] = []
        if st == "active":
            for row in vault._conn.execute(
                "SELECT * FROM world_entries WHERE world_id=? AND archived=0 AND status='active' "
                "AND lower(entry_type)=lower(?) AND lower(name)=lower(?) AND valid_from=? ORDER BY updated_at DESC",
                (world_id, et, nm, vf),
            ).fetchall():
                before = dict(row)
                vault._conn.execute(
                    "UPDATE world_entries SET status='superseded', updated_at=? WHERE id=?",
                    (ts, before["id"]),
                )
                ops.append(
                    {
                        "table": "world_entries",
                        "row_id": before["id"],
                        "before": before,
                        "after": vault._raw_row("world_entries", before["id"]),
                    }
                )
        supersedes_id = str(ops[0]["row_id"]) if ops else ""
        vault._conn.execute(
            "INSERT INTO world_entries (id, world_id, truth_mode, entry_type, name, summary, timeline_date, sources_json, status, supersedes_id, valid_from, valid_until, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                eid,
                world_id,
                mode,
                et,
                nm,
                summary.strip(),
                timeline_date.strip(),
                json.dumps([str(s).strip() for s in (sources or []) if str(s).strip()]),
                st,
                supersedes_id,
                vf,
                vu,
                ts,
                ts,
            ),
        )
        ops.append(
            {
                "table": "world_entries",
                "row_id": eid,
                "before": None,
                "after": vault._raw_row("world_entries", eid),
            }
        )
        vault._record_undo_ops(
            f"world:{world_id}",
            f"{'Superseded' if supersedes_id else 'Added'} {mode} '{nm}'",
            ops,
        )
        vault._commit()
        return (
            decode_row(
                vault._conn.execute("SELECT * FROM world_entries WHERE id=?", (eid,)).fetchone()
            )
            or {}
        )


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
        ts, contrib, ov_id = (
            now_iso(),
            contributed_by.strip() or str(before.get("contributed_by") or ""),
            ""
            if canon_tier == "primary"
            else (overrides_entry_id.strip() or str(before.get("overrides_entry_id") or "")),
        )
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
        return (
            decode_row(
                vault._conn.execute(
                    "SELECT * FROM world_entries WHERE id=?", (entry_id,)
                ).fetchone()
            )
            or {}
        )


def _section_changed(existing: dict[str, Any], item: dict[str, Any]) -> bool:
    return any(
        (
            bool(existing.get(k, 1)) != bool(item[k])
            if k == "include_in_edition"
            else str(existing.get(k) or "") != str(item[k] or "")
        )
        for k in (
            "title",
            "act_title",
            "prose",
            "beat_goal",
            "pov",
            "location",
            "timeline_date",
            "include_in_edition",
        )
    )


def prose_stamp(text: str) -> str:
    return f"{len(text)}:{hashlib.sha256(text.encode()).hexdigest()}"


def _is_disjoint_append(local: str, incoming: str, base: str) -> bool:
    length = int(base.split(":", 1)[0])
    suffix = local[length:]
    return bool(
        length
        and incoming
        and suffix
        and suffix[0].isspace()
        and prose_stamp(local[:length]) == base
        and not incoming.endswith(suffix)
        and not incoming.startswith(local[:length])
    )


def _merge_legacy_no_base(local: str, incoming: str) -> str:
    """For migrated links with NULL prose_base, never block and never overwrite writer prose."""
    if not incoming or local.startswith(incoming):
        return local
    if incoming.startswith(local):
        return incoming
    return f"{local}\n\n---\n[Codex pull]\n{incoming}"


def merge_pulled_prose(local: str, incoming: str, base: str | None) -> str:
    """Merge Codex prose into Vault prose: identical, unchanged side, disjoint append, or non-destructive legacy NULL base."""
    if local == incoming or (base is None and not local) or prose_stamp(local) == base:
        return incoming
    if prose_stamp(incoming) == base:
        return local
    if base is None:
        return _merge_legacy_no_base(local, incoming)
    if _is_disjoint_append(local, incoming, base):
        return incoming + local[int(base.split(":", 1)[0]) :]
    raise ValueError(
        "Pull paused. Compare local and Codex prose before replacing edits. No scenes changed."
    )


def sync_codex_story_to_vault(host: MegaAppHost, work_id: str, story_id: int) -> dict[str, Any]:
    """Pull scenes and drafted prose from a Codex Story back into a Vault Work."""
    from codex_app.db import Act, Scene
    from codex_app.domain.tiptap import read_document
    from codex_app.services.changesets import require_active_story
    from sqlalchemy import select

    with host.codex_sf() as session:
        require_active_story(session, int(story_id), owner_id=host.owner_id, for_update=False)
        acts = {
            a.id: a.title for a in session.scalars(select(Act).where(Act.story_id == int(story_id)))
        }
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
            for sc in session.scalars(
                select(Scene)
                .where(Scene.story_id == int(story_id))
                .order_by(Scene.act_id.asc(), Scene.position.asc())
            )
        ]

    from sov_shell.lifecycle import atomic_batch

    with atomic_batch(host.vault, f"work:{work_id}", "Pull Codex scenes"):
        if not host.vault._conn.in_transaction:
            host.vault._conn.execute("BEGIN IMMEDIATE")
        active_by_id = {
            str(sec["id"]): sec for sec in host.vault.get_work_bundle(work_id)["sections"]
        }
        linked, stamps = {}, {}
        for scene, section, stamp in host.vault._conn.execute(
            "SELECT codex_scene_id, section_id, prose_base FROM codex_scene_links WHERE story_id=? AND work_id=?",
            (int(story_id), work_id),
        ):
            linked[scene], stamps[scene] = section, stamp
        updated, created = 0, 0
        for item in pulled:
            sc_id = int(item.pop("codex_scene_id"))
            stamp = prose_stamp(item["prose"])
            if (sec_id := linked.get(sc_id)) and sec_id in active_by_id:
                item["prose"] = merge_pulled_prose(
                    active_by_id[sec_id]["prose"], item["prose"], stamps[sc_id]
                )
                if _section_changed(active_by_id[sec_id], item):
                    host.vault.update_section(sec_id, item)
                    updated += 1
            else:
                new_sec = host.vault.add_section(work_id, **item)
                sec_id = new_sec["id"]
                created += 1
            host.vault._conn.execute(
                "INSERT OR REPLACE INTO codex_scene_links "
                "(story_id,codex_scene_id,work_id,section_id,prose_base) VALUES (?,?,?,?,?)",
                (int(story_id), sc_id, work_id, sec_id, stamp),
            )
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
