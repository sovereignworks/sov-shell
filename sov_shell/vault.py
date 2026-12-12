"""Canonical Unified Vault for SovereignWorks v2 (Authors, Worlds, Works, Milestones, Cutting Room Floor, Undo)."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from sov_shell.lifecycle import (
    STAGE_INDEX,
    compute_lifecycle,
    ensure_lifecycle_columns,
    normalize_stage,
)
from sov_shell.vault_schema import (
    DOC_TYPES,
    SCHEMA_SQL,
    TRUTH_MODES,
    compute_diagnostics,
    count_words,
    decode_row,
    estimate_pages_and_spine,
    now_iso,
    seed_vault_if_empty,
)


class UnifiedVault:
    """Single canonical Object Store for SovereignWorks with unified Undo & Cutting Room Floor."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._batch_ops: list[dict[str, Any]] | None = None
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()
        with self._lock:
            seed_vault_if_empty(self._conn)
            ensure_lifecycle_columns(self._conn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _commit(self) -> None:
        if self._batch_ops is None:
            self._conn.commit()

    def _record_undo_ops(self, scope: str, summary: str, ops: list[dict[str, Any]]) -> int:
        if self._batch_ops is not None:
            self._batch_ops.extend(ops)
            return 0
        self._conn.execute("DELETE FROM vault_undo WHERE undone = 1 AND scope = ?", (scope,))
        cur = self._conn.execute(
            "INSERT INTO vault_undo (scope, summary, ops_json, created_at) VALUES (?, ?, ?, ?)",
            (scope, summary, json.dumps(ops), now_iso()),
        )
        return int(cur.lastrowid or 0)

    def _record_undo(
        self,
        scope: str,
        summary: str,
        table: str,
        row_id: str,
        before: dict | None,
        after: dict | None,
    ) -> int:
        return self._record_undo_ops(
            scope, summary, [{"table": table, "row_id": row_id, "before": before, "after": after}]
        )

    def _raw_row(self, table: str, row_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def _apply_raw(self, table: str, row_id: str, state: dict[str, Any] | None) -> None:
        if state is None:
            self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
            return
        cols = list(state.keys())
        ph = ", ".join("?" for _ in cols)
        upd = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "id")
        self._conn.execute(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph}) ON CONFLICT(id) DO UPDATE SET {upd}",
            [state[c] for c in cols],
        )

    def get_author_profile(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM author_profiles WHERE is_default = 1 LIMIT 1"
            ).fetchone()
            return decode_row(row) or {
                "id": "default",
                "pen_name": "Author",
                "bio": "",
                "co_authors": [],
            }

    def update_author_profile(
        self, *, pen_name: str, bio: str = "", co_authors: list[str] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            before = self._raw_row("author_profiles", "default")
            co = [str(c).strip() for c in (co_authors or []) if str(c).strip()]
            self._conn.execute(
                "UPDATE author_profiles SET pen_name=?, bio=?, co_authors_json=?, updated_at=? WHERE id='default'",
                (pen_name.strip() or "Author", bio.strip(), json.dumps(co), now_iso()),
            )
            after = self._raw_row("author_profiles", "default")
            self._record_undo(
                "author:default",
                f"Updated author profile ({pen_name.strip()})",
                "author_profiles",
                "default",
                before,
                after,
            )
            self._commit()
            return self.get_author_profile()

    def list_worlds(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM worlds ORDER BY updated_at DESC"
                ).fetchall()
            ]

    def create_world(self, *, name: str, description: str = "", genre: str = "") -> dict[str, Any]:
        wid, ts = f"world_{uuid.uuid4().hex[:8]}", now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO worlds (id, name, description, genre, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (wid, name.strip(), description.strip(), genre.strip(), ts, ts),
            )
            self._record_undo(
                f"world:{wid}",
                f"Created world '{name.strip()}'",
                "worlds",
                wid,
                None,
                self._raw_row("worlds", wid),
            )
            self._commit()
            return self._raw_row("worlds", wid) or {}

    def list_works(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM works ORDER BY updated_at DESC").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                w = decode_row(r)
                assert w is not None
                wc = int(
                    self._conn.execute(
                        "SELECT COALESCE(SUM(word_count), 0) FROM sections WHERE work_id=? AND archived=0",
                        (w["id"],),
                    ).fetchone()[0]
                )
                pages, spine = estimate_pages_and_spine(wc, w["paper_stock"])
                mc = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM draft_milestones WHERE work_id=?", (w["id"],)
                    ).fetchone()[0]
                )
                w.update(
                    word_count=wc, estimated_pages=pages, spine_width_in=spine, milestone_count=mc
                )
                out.append(w)
            return out

    def create_work(
        self,
        *,
        title: str,
        doc_type: str = "novel",
        world_id: str | None = None,
        premise: str = "",
        authors: list[str] | None = None,
        target_words: int | None = None,
    ) -> dict[str, Any]:
        dtype = doc_type if doc_type in DOC_TYPES else "novel"
        wid, ts = f"work_{uuid.uuid4().hex[:8]}", now_iso()
        with self._lock:
            prof = self.get_author_profile()
            byline = (
                authors if authors is not None else [prof["pen_name"], *prof.get("co_authors", [])]
            )
            byline = [str(a).strip() for a in byline if str(a).strip()] or ["Author"]
            w_world = (
                world_id or self.create_world(name=f"{title.strip()} World", genre=dtype)["id"]
            )
            default_words = {"novel": 80000, "short_story": 5000, "article": 2000, "essay": 2500}[
                dtype
            ]
            self._conn.execute(
                "INSERT INTO works (id, doc_type, phase, unlocked_stage, draft_number, title, authors_json, world_id, premise, target_words, created_at, updated_at) VALUES (?, ?, 'prewriting', 'prewriting', 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    wid,
                    dtype,
                    title.strip(),
                    json.dumps(byline),
                    w_world,
                    premise.strip(),
                    int(target_words or default_words),
                    ts,
                    ts,
                ),
            )
            self._record_undo(
                f"work:{wid}",
                f"Created {dtype} '{title.strip()}'",
                "works",
                wid,
                None,
                self._raw_row("works", wid),
            )
            self._commit()
            return self.get_work_bundle(wid)

    def update_work(
        self, work_id: str, patch: dict[str, Any], *, allow_lifecycle_fields: bool = False
    ) -> dict[str, Any]:
        allowed = {
            "title",
            "subtitle",
            "phase",
            "outline_style",
            "doc_type",
            "world_id",
            "premise",
            "universal_truth",
            "logline",
            "target_words",
            "trim_size",
            "paper_stock",
            "isbn",
            "blurb",
            "series_name",
            "series_number",
            "cover_project_id",
            "active_draft_name",
            "genre",
            "pinned_ending",
            "prose_mode",
        }
        if allow_lifecycle_fields:
            allowed |= {"unlocked_stage", "draft_number"}
        with self._lock:
            before = self._raw_row("works", work_id)
            if not before:
                raise KeyError(f"work_not_found:{work_id}")
            updates: dict[str, Any] = {k: v for k, v in patch.items() if k in allowed}
            if "unlocked_stage" in updates:
                updates["unlocked_stage"] = normalize_stage(str(updates["unlocked_stage"]))
            for key, kind in (("authors", list), ("mice", list), ("emotional_arc", dict)):
                if isinstance(patch.get(key), kind):
                    val = patch[key]
                    updates[f"{key}_json"] = json.dumps(
                        [str(x).strip() for x in val if str(x).strip()] if kind is list else val
                    )
            if "phase" in updates:
                target_st = normalize_stage(str(updates["phase"]))
                unlocked_st = normalize_stage(
                    str(
                        updates.get("unlocked_stage")
                        or before.get("unlocked_stage")
                        or before["phase"]
                    )
                )
                if STAGE_INDEX[target_st] > STAGE_INDEX[unlocked_st]:
                    raise PermissionError(f"stage_locked:{target_st}")
                updates["phase"] = target_st
            if updates:
                updates["updated_at"] = now_iso()
                assigns = ", ".join(f"{k}=?" for k in updates)
                self._conn.execute(
                    f"UPDATE works SET {assigns} WHERE id=?", [*updates.values(), work_id]
                )
                self._record_undo(
                    f"work:{work_id}",
                    f"Updated '{before['title']}'",
                    "works",
                    work_id,
                    before,
                    self._raw_row("works", work_id),
                )
                self._commit()
            return self.get_work_bundle(work_id)

    def add_section(
        self,
        work_id: str,
        *,
        title: str,
        beat_goal: str = "",
        pov: str = "",
        location: str = "",
        timeline_date: str = "",
        prose: str = "",
        act_title: str = "Act I",
        chapter_title: str = "Chapter 1",
        beat_type: str = "scene",
        swain: dict[str, str] | None = None,
        include_in_edition: bool = True,
    ) -> dict[str, Any]:
        sid, ts = f"sec_{uuid.uuid4().hex[:8]}", now_iso()
        with self._lock:
            if not self._raw_row("works", work_id):
                raise KeyError(f"work_not_found:{work_id}")
            pos = int(
                self._conn.execute(
                    "SELECT COALESCE(MAX(position), 0) + 1 FROM sections WHERE work_id=?",
                    (work_id,),
                ).fetchone()[0]
            )
            self._conn.execute(
                "INSERT INTO sections (id, work_id, position, title, beat_goal, pov, location, timeline_date, prose, word_count, act_title, chapter_title, beat_type, swain_json, include_in_edition, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sid,
                    work_id,
                    pos,
                    title.strip(),
                    beat_goal.strip(),
                    pov.strip(),
                    location.strip(),
                    timeline_date.strip(),
                    prose,
                    count_words(prose),
                    act_title.strip() or "Act I",
                    chapter_title.strip() or "Chapter 1",
                    beat_type.strip() or "scene",
                    json.dumps(swain or {}),
                    int(bool(include_in_edition)),
                    ts,
                    ts,
                ),
            )
            self._record_undo(
                f"work:{work_id}",
                f"Added section '{title.strip()}'",
                "sections",
                sid,
                None,
                self._raw_row("sections", sid),
            )
            self._commit()
            return (
                decode_row(
                    self._conn.execute("SELECT * FROM sections WHERE id=?", (sid,)).fetchone()
                )
                or {}
            )

    def update_section(self, section_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "title",
            "beat_goal",
            "pov",
            "location",
            "timeline_date",
            "prose",
            "status",
            "position",
            "act_title",
            "chapter_title",
            "beat_type",
            "include_in_edition",
        }
        with self._lock:
            before = self._raw_row("sections", section_id)
            if not before:
                raise KeyError(f"section_not_found:{section_id}")
            updates = {k: v for k, v in patch.items() if k in allowed}
            if "prose" in updates:
                updates["word_count"] = count_words(str(updates["prose"]))
            if "swain" in patch and isinstance(patch["swain"], dict):
                updates["swain_json"] = json.dumps(patch["swain"])
            if updates:
                updates["updated_at"] = now_iso()
                assigns = ", ".join(f"{k}=?" for k in updates)
                self._conn.execute(
                    f"UPDATE sections SET {assigns} WHERE id=?", [*updates.values(), section_id]
                )
                self._record_undo(
                    f"work:{before['work_id']}",
                    f"Edited section '{before['title']}'",
                    "sections",
                    section_id,
                    before,
                    self._raw_row("sections", section_id),
                )
                self._commit()
            return (
                decode_row(
                    self._conn.execute(
                        "SELECT * FROM sections WHERE id=?", (section_id,)
                    ).fetchone()
                )
                or {}
            )

    def archive_section_to_scrapbook(self, section_id: str) -> dict[str, Any]:
        with self._lock:
            before = self._raw_row("sections", section_id)
            if not before:
                raise KeyError(f"section_not_found:{section_id}")
            ts, scrap_id = now_iso(), f"scrap_{uuid.uuid4().hex[:8]}"
            self._conn.execute(
                "UPDATE sections SET archived=1, updated_at=? WHERE id=?", (ts, section_id)
            )
            self._conn.execute(
                "INSERT INTO scrapbook_items (id, work_id, kind, title, content, source_ref, created_at) VALUES (?, ?, 'cut_scene', ?, ?, ?, ?)",
                (
                    scrap_id,
                    before["work_id"],
                    before["title"],
                    before["prose"] or before["beat_goal"],
                    f"section:{section_id}",
                    ts,
                ),
            )
            self._record_undo_ops(
                f"work:{before['work_id']}",
                f"Moved '{before['title']}' to Cutting Room Floor",
                [
                    {
                        "table": "sections",
                        "row_id": section_id,
                        "before": before,
                        "after": self._raw_row("sections", section_id),
                    },
                    {
                        "table": "scrapbook_items",
                        "row_id": scrap_id,
                        "before": None,
                        "after": self._raw_row("scrapbook_items", scrap_id),
                    },
                ],
            )
            self._commit()
            return {"archived_section_id": section_id, "scrapbook_id": scrap_id}

    def add_world_entry(
        self,
        world_id: str,
        *,
        truth_mode: str,
        entry_type: str,
        name: str,
        summary: str = "",
        timeline_date: str = "",
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        mode = truth_mode if truth_mode in TRUTH_MODES else "fictional_canon"
        eid, ts = f"ent_{uuid.uuid4().hex[:8]}", now_iso()
        srcs = [str(s).strip() for s in (sources or []) if str(s).strip()]
        with self._lock:
            if not self._raw_row("worlds", world_id):
                raise KeyError(f"world_not_found:{world_id}")
            self._conn.execute(
                "INSERT INTO world_entries (id, world_id, truth_mode, entry_type, name, summary, timeline_date, sources_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    world_id,
                    mode,
                    entry_type.strip() or "fact",
                    name.strip(),
                    summary.strip(),
                    timeline_date.strip(),
                    json.dumps(srcs),
                    ts,
                    ts,
                ),
            )
            self._record_undo(
                f"world:{world_id}",
                f"Added {mode} '{name.strip()}'",
                "world_entries",
                eid,
                None,
                self._raw_row("world_entries", eid),
            )
            self._commit()
            return (
                decode_row(
                    self._conn.execute("SELECT * FROM world_entries WHERE id=?", (eid,)).fetchone()
                )
                or {}
            )

    def archive_entry_to_scrapbook(self, entry_id: str) -> dict[str, Any]:
        with self._lock:
            before = self._raw_row("world_entries", entry_id)
            if not before:
                raise KeyError(f"entry_not_found:{entry_id}")
            ts, scrap_id = now_iso(), f"scrap_{uuid.uuid4().hex[:8]}"
            self._conn.execute(
                "UPDATE world_entries SET archived=1, updated_at=? WHERE id=?", (ts, entry_id)
            )
            self._conn.execute(
                "INSERT INTO scrapbook_items (id, world_id, kind, title, content, source_ref, created_at) VALUES (?, ?, 'cut_entry', ?, ?, ?, ?)",
                (
                    scrap_id,
                    before["world_id"],
                    before["name"],
                    before["summary"],
                    f"entry:{entry_id}",
                    ts,
                ),
            )
            self._record_undo_ops(
                f"world:{before['world_id']}",
                f"Archived '{before['name']}' to Cutting Room Floor",
                [
                    {
                        "table": "world_entries",
                        "row_id": entry_id,
                        "before": before,
                        "after": self._raw_row("world_entries", entry_id),
                    },
                    {
                        "table": "scrapbook_items",
                        "row_id": scrap_id,
                        "before": None,
                        "after": self._raw_row("scrapbook_items", scrap_id),
                    },
                ],
            )
            self._commit()
            return {"archived_entry_id": entry_id, "scrapbook_id": scrap_id}

    def add_scrapbook_item(
        self,
        *,
        work_id: str | None = None,
        world_id: str | None = None,
        kind: str = "idea",
        title: str,
        content: str = "",
        source_ref: str = "",
    ) -> dict[str, Any]:
        sid, ts = f"scrap_{uuid.uuid4().hex[:8]}", now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO scrapbook_items (id, work_id, world_id, kind, title, content, source_ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sid,
                    work_id,
                    world_id,
                    kind.strip() or "idea",
                    title.strip(),
                    content.strip(),
                    source_ref.strip(),
                    ts,
                ),
            )
            self._commit()
            return self._raw_row("scrapbook_items", sid) or {}

    def save_milestone(
        self, work_id: str, *, name: str, note: str = "", record_undo: bool = True
    ) -> dict[str, Any]:
        mid, ts = f"ms_{uuid.uuid4().hex[:8]}", now_iso()
        with self._lock:
            work = self._raw_row("works", work_id)
            if not work:
                raise KeyError(f"work_not_found:{work_id}")
            secs = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM sections WHERE work_id=? AND archived=0 ORDER BY position",
                    (work_id,),
                ).fetchall()
            ]
            wc = sum(int(s["word_count"]) for s in secs)
            self._conn.execute(
                "INSERT INTO draft_milestones (id, work_id, name, note, phase, snapshot_json, word_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    work_id,
                    name.strip(),
                    note.strip(),
                    work["phase"],
                    json.dumps({"work": work, "sections": secs}),
                    wc,
                    ts,
                ),
            )
            self._conn.execute(
                "UPDATE works SET active_draft_name=?, updated_at=? WHERE id=?",
                (name.strip(), ts, work_id),
            )
            if record_undo:
                self._record_undo_ops(
                    f"work:{work_id}",
                    f"Saved milestone '{name.strip()}'",
                    [
                        {
                            "table": "draft_milestones",
                            "row_id": mid,
                            "before": None,
                            "after": self._raw_row("draft_milestones", mid),
                        },
                        {
                            "table": "works",
                            "row_id": work_id,
                            "before": work,
                            "after": self._raw_row("works", work_id),
                        },
                    ],
                )
            self._commit()
            return {
                "id": mid,
                "work_id": work_id,
                "name": name.strip(),
                "note": note.strip(),
                "phase": work["phase"],
                "word_count": wc,
                "created_at": ts,
            }

    def restore_milestone(self, work_id: str, milestone_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM draft_milestones WHERE id=? AND work_id=?", (milestone_id, work_id)
            ).fetchone()
            if not row:
                raise KeyError(f"milestone_not_found:{milestone_id}")
            before_work, before_secs = (
                self._raw_row("works", work_id),
                {
                    str(r["id"]): dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM sections WHERE work_id=?", (work_id,)
                    ).fetchall()
                },
            )
            self.save_milestone(
                work_id,
                name=f"Auto-backup before '{row['name']}'",
                note="Automatic safety snapshot",
                record_undo=False,
            )
            snap = json.loads(row["snapshot_json"])
            self._conn.execute(
                "UPDATE works SET phase=?, title=?, subtitle=?, premise=?, universal_truth=?, logline=?, active_draft_name=?, updated_at=? WHERE id=?",
                (
                    snap["work"]["phase"],
                    snap["work"]["title"],
                    snap["work"]["subtitle"],
                    snap["work"]["premise"],
                    snap["work"]["universal_truth"],
                    snap["work"]["logline"],
                    row["name"],
                    now_iso(),
                    work_id,
                ),
            )
            self._conn.execute("UPDATE sections SET archived=1 WHERE work_id=?", (work_id,))
            for s in snap["sections"]:
                self._apply_raw("sections", s["id"], {**s, "archived": 0})
            self._record_undo_ops(
                f"work:{work_id}",
                f"Restored milestone '{row['name']}'",
                [
                    {
                        "table": "works",
                        "row_id": work_id,
                        "before": before_work,
                        "after": self._raw_row("works", work_id),
                    },
                    *[
                        {
                            "table": "sections",
                            "row_id": sid,
                            "before": before_secs.get(sid),
                            "after": self._raw_row("sections", sid),
                        }
                        for sid in sorted(
                            set(before_secs) | {str(s["id"]) for s in snap["sections"]}
                        )
                    ],
                ],
            )
            self._commit()
            return self.get_work_bundle(work_id)

    def _step_undo(self, direction: str, scope: str | None = None) -> dict[str, Any]:
        is_undo = direction == "undo"
        src_u, dst_u, order = (0, 1, "DESC") if is_undo else (1, 0, "ASC")
        with self._lock:
            sql = f"SELECT * FROM vault_undo WHERE undone=?{' AND scope=?' if scope else ''} ORDER BY seq {order} LIMIT 1"
            row = self._conn.execute(sql, (src_u, scope) if scope else (src_u,)).fetchone()
            if not row:
                return {"ok": False, "message": f"Nothing to {direction}."}
            ops = json.loads(row["ops_json"])
            for op in reversed(ops) if is_undo else ops:
                self._apply_raw(op["table"], op["row_id"], op["before" if is_undo else "after"])
            self._conn.execute("UPDATE vault_undo SET undone=? WHERE seq=?", (dst_u, row["seq"]))
            self._conn.commit()
            return {
                "ok": True,
                "action": direction,
                "summary": row["summary"],
                "scope": row["scope"],
            }

    def undo(self, *, scope: str | None = None) -> dict[str, Any]:
        return self._step_undo("undo", scope=scope)

    def redo(self, *, scope: str | None = None) -> dict[str, Any]:
        return self._step_undo("redo", scope=scope)

    def get_work_bundle(self, work_id: str) -> dict[str, Any]:
        with self._lock:
            work = decode_row(
                self._conn.execute("SELECT * FROM works WHERE id=?", (work_id,)).fetchone()
            )
            if not work:
                raise KeyError(f"work_not_found:{work_id}")
            sections = [
                s
                for s in (
                    decode_row(r)
                    for r in self._conn.execute(
                        "SELECT * FROM sections WHERE work_id=? AND archived=0 ORDER BY position, created_at",
                        (work_id,),
                    ).fetchall()
                )
                if s is not None
            ]
            world = self._raw_row("worlds", work["world_id"]) if work.get("world_id") else None
            entries = [
                e
                for e in (
                    decode_row(r)
                    for r in self._conn.execute(
                        "SELECT * FROM world_entries WHERE world_id=? AND archived=0 ORDER BY timeline_date, name",
                        (work.get("world_id") or "",),
                    ).fetchall()
                )
                if e is not None
            ]
            milestones = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, work_id, name, note, phase, word_count, created_at FROM draft_milestones WHERE work_id=? ORDER BY created_at DESC",
                    (work_id,),
                ).fetchall()
            ]
            scrapbook = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM scrapbook_items WHERE work_id=? OR (world_id IS NOT NULL AND world_id=?) ORDER BY created_at DESC",
                    (work_id, work.get("world_id") or ""),
                ).fetchall()
            ]
            wc = sum(int(s["word_count"]) for s in sections)
            pages, spine = estimate_pages_and_spine(wc, work["paper_stock"])
            work.update(word_count=wc, estimated_pages=pages, spine_width_in=spine)
            work_scope = f"work:{work_id}"
            undo_cnt = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM vault_undo WHERE undone=0 AND scope=?", (work_scope,)
                ).fetchone()[0]
            )
            redo_cnt = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM vault_undo WHERE undone=1 AND scope=?", (work_scope,)
                ).fetchone()[0]
            )
            diags = compute_diagnostics(work, sections, entries)
            return {
                "work": work,
                "world": world,
                "sections": sections,
                "entries": entries,
                "milestones": milestones,
                "scrapbook": scrapbook,
                "diagnostics": diags,
                "lifecycle": compute_lifecycle(work, sections, entries, milestones, diags),
                "undo_available": undo_cnt,
                "redo_available": redo_cnt,
            }
