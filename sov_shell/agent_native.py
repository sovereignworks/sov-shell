"""Agent-Native Shell Layer: generic Command Bus + dry-run previews, SSE live sync, UI state, Vault->Codex sync."""

from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import anyio
from fastapi import Cookie, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from sov_shell.host import MegaAppHost

_VALID_CODEX_DOCS = frozenset({"novel", "short_story", "article", "essay"})
_VALID_ENTRY_TYPES = frozenset(
    {
        "source",
        "fact",
        "event",
        "character",
        "location",
        "item",
        "faction",
        "world_rule",
        "claim",
        "quote",
        "counterargument",
    }
)


_CODEX_V1_1_COLS: tuple[tuple[str, str, str], ...] = (
    ("stories", "world_id", "INTEGER"),
    ("stories", "series_id", "INTEGER"),
    ("stories", "canon_tier", "VARCHAR(16) NOT NULL DEFAULT 'primary'"),
    ("stories", "series_order", "INTEGER"),
    ("scenes", "provenance", "VARCHAR(32) NOT NULL DEFAULT 'author_stated'"),
    ("scenes", "provenance_reason", "VARCHAR(400)"),
    ("scenes", "include_in_edition", "BOOLEAN NOT NULL DEFAULT 1"),
    ("codex_entries", "provenance", "VARCHAR(32) NOT NULL DEFAULT 'author_stated'"),
    ("codex_entries", "provenance_reason", "VARCHAR(400)"),
    ("codex_changesets", "actor_type", "VARCHAR(16) NOT NULL DEFAULT 'human'"),
    ("codex_changesets", "actor_id", "VARCHAR(80) NOT NULL DEFAULT 'user'"),
    ("codex_changesets", "transaction_id", "VARCHAR(64)"),
    ("codex_changesets", "turn_id", "VARCHAR(64)"),
)


def ensure_codex_v1_1_columns(engine: Any) -> None:
    with engine.begin() as conn:
        for table, col, ddl in _CODEX_V1_1_COLS:
            existing = {
                r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
            }
            if existing and col not in existing:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


class CommandBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = Field(default_factory=dict)
    scope: str = ""
    lane: str = "qwen-aule-local"
    dry_run: bool = False


class UIStateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active_work_id: str | None = None
    active_studio: str | None = None
    selected_section_id: str | None = None
    active_filters: dict[str, Any] | None = None


class ShellEventBus:
    """In-process live SSE event bus + shared UI context for SovereignWorks Shell."""

    def __init__(self) -> None:
        self._cond, self._seq = threading.Condition(), 0
        self._events: deque[dict[str, Any]] = deque(maxlen=200)
        self._ui_state: dict[str, Any] = {
            "active_work_id": None,
            "active_studio": "write",
            "selected_section_id": None,
            "active_filters": {},
            "updated_at": None,
        }

    def publish(
        self,
        event_type: str,
        *,
        command: str = "",
        scope: str = "",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._cond:
            self._seq += 1
            evt = {
                "seq": self._seq,
                "event_type": event_type,
                "command": command,
                "scope": scope,
                "detail": dict(detail or {}),
                "ts": datetime.now(UTC).isoformat(),
            }
            self._events.append(evt)
            self._cond.notify_all()
            return evt

    def since(self, since_seq: int = 0) -> list[dict[str, Any]]:
        with self._cond:
            return [dict(e) for e in self._events if int(e["seq"]) > since_seq]

    def wait_for(self, since_seq: int, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        with self._cond:
            if not (evts := [dict(e) for e in self._events if int(e["seq"]) > since_seq]):
                self._cond.wait(timeout=max(0.05, timeout_s))
                evts = [dict(e) for e in self._events if int(e["seq"]) > since_seq]
            return evts

    def get_ui_state(self) -> dict[str, Any]:
        with self._cond:
            return dict(self._ui_state)

    def set_ui_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            for key in ("active_work_id", "active_studio", "selected_section_id"):
                if patch.get(key) is not None:
                    self._ui_state[key] = str(patch[key])[:120] or None
            if isinstance(patch.get("active_filters"), dict):
                self._ui_state["active_filters"] = dict(patch["active_filters"])
            self._ui_state["updated_at"] = datetime.now(UTC).isoformat()
            snap = dict(self._ui_state)
        self.publish("ui_state_updated", command="shell.set_ui_state", detail=snap)
        return snap


def _ensure_act(host: MegaAppHost, story_id: int, act_ids: dict[str, int], title: str) -> int:
    if title not in act_ids:
        created = host.handlers["codex.add_section"](
            {
                "story_id": story_id,
                "title": title,
                "actor_type": "human",
                "actor_id": "vault-import",
            }
        )
        act_ids[title] = int(created["section_id"])
    return act_ids[title]


def _apply_swain_sequel_and_day(host: MegaAppHost, unit_id: int, sw: dict[str, Any]) -> None:
    from codex_app.db import Scene

    with host.codex_sf() as s:
        if (sc := s.get(Scene, unit_id)) is None:
            return
        sc.sequel_emotion = str(sw.get("emotion") or "")[:2000] or None
        sc.sequel_thought = str(sw.get("thought") or "")[:2000] or None
        sc.sequel_decision = str(sw.get("decision") or "")[:2000] or None
        sc.sequel_action = (
            str(sw.get("action_to_new_goal") or sw.get("action") or "")[:2000] or None
        )
        if (raw_day := str(sw.get("day_number") or "").strip()).isdigit():
            sc.day_number = int(raw_day)
        s.commit()


def _import_one_section(host: MegaAppHost, story_id: int, act_id: int, sec: dict[str, Any]) -> int:
    sw = sec.get("swain") if isinstance(sec.get("swain"), dict) else {}
    unit = host.handlers["codex.add_unit"](
        {
            "story_id": story_id,
            "section_id": act_id,
            "title": str(sec.get("title") or "Untitled Scene"),
            "timeline_date": sec.get("timeline_date") or None,
            "viewpoint_name": sec.get("pov") or None,
            "setting_name": sec.get("location") or None,
            "beat_summary": sec.get("beat_goal") or None,
            "goal": sw.get("goal") or None,
            "conflict": sw.get("conflict") or None,
            "disaster": sw.get("disaster") or None,
            "include_in_edition": bool(sec.get("include_in_edition", 1)),
            "actor_type": "human",
            "actor_id": "vault-import",
        }
    )
    unit_id = int(unit["unit_id"])
    if sw:
        _apply_swain_sequel_and_day(host, unit_id, sw)
    from sov_shell.world_sync import prose_stamp

    prose = str(sec.get("prose") or "").strip()
    words = 0
    if prose:
        words = int(
            host.handlers["codex.write_unit_prose"](
                {
                    "story_id": story_id,
                    "unit_id": unit_id,
                    "prose_text": prose,
                    "actor_type": "human",
                    "actor_id": "vault-import",
                }
            ).get("word_count")
            or 0
        )
    with host.vault._lock:
        host.vault._conn.execute(
            "INSERT OR REPLACE INTO codex_scene_links (story_id, codex_scene_id, work_id, section_id, prose_base) VALUES (?, ?, ?, ?, ?)",
            (story_id, unit_id, str(sec["work_id"]), str(sec["id"]), prose_stamp(prose)),
        )
        host.vault._commit()
    return words


def _import_entries(host: MegaAppHost, story_id: int, entries: list[dict[str, Any]]) -> int:
    for ent in entries:
        etype = str(ent.get("entry_type") or "fact")
        host.handlers["codex.upsert_entry"](
            {
                "story_id": story_id,
                "truth_mode": str(ent.get("truth_mode") or "fictional_canon"),
                "entry_type": etype if etype in _VALID_ENTRY_TYPES else "fact",
                "name": str(ent.get("name") or "Untitled"),
                "summary": str(ent.get("summary") or ""),
                "timeline_date": ent.get("timeline_date") or None,
                "sources": list(ent.get("sources") or []),
                "actor_type": "human",
                "actor_id": "vault-import",
            }
        )
    return len(entries)


def _import_scrapbook(host: MegaAppHost, story_id: int, items: list[dict[str, Any]]) -> int:
    if (fn := host.handlers.get("codex.add_scrapbook_item")) is None:
        return 0
    for item in items:
        fn(
            {
                "story_id": story_id,
                "title": str(item.get("title") or "Untitled Note"),
                "content": str(item.get("content") or ""),
                "kind": str(item.get("kind") or "idea"),
                "source_ref": str(item.get("source_ref") or ""),
            }
        )
    return len(items)


def import_vault_work_to_codex(host: MegaAppHost, work_id: str) -> dict[str, Any]:
    """Deterministically import a Vault Work (acts, scenes, prose, bible, scrapbook) into The Infinite Codex."""
    bundle = host.vault.get_work_bundle(work_id)
    work, raw_doc = bundle["work"], str(bundle["work"].get("doc_type") or "novel")
    created = host.handlers["codex.create_work"](
        {
            "title": str(work["title"]),
            "doc_type": raw_doc if raw_doc in _VALID_CODEX_DOCS else "novel",
            "template": "blank",
            "genre": str(work.get("genre") or "") or None,
            "target_word_count": int(work.get("target_words") or 0) or None,
            "actor_type": "human",
            "actor_id": "vault-import",
        }
    )
    story_id, act_ids, sections = int(created["story_id"]), {}, bundle.get("sections") or []
    total_words = sum(
        _import_one_section(
            host,
            story_id,
            _ensure_act(
                host, story_id, act_ids, str(sec.get("act_title") or "Act I").strip() or "Act I"
            ),
            sec,
        )
        for sec in sections
    )
    if (ms_fn := host.handlers.get("codex.save_milestone")) is not None:
        ms_fn({"story_id": story_id, "name": "Imported from Vault", "note": f"work_id={work_id}"})
    return {
        "ok": True,
        "work_id": work_id,
        "story_id": story_id,
        "imported_scenes": len(sections),
        "imported_entries": _import_entries(host, story_id, bundle.get("entries") or []),
        "imported_scrapbook": _import_scrapbook(host, story_id, bundle.get("scrapbook") or []),
        "word_count": total_words,
    }


async def _stream_shell_events(
    bus: ShellEventBus, request: Request, start_cursor: int, once: bool
) -> AsyncIterator[str]:
    cursor = start_cursor
    while True:
        evts = bus.since(cursor)
        for evt in evts:
            cursor = int(evt["seq"])
            yield f"id: {evt['seq']}\nevent: {evt['event_type']}\ndata: {json.dumps(evt)}\n\n"
        if not evts:
            yield ": keepalive\n\n"
        if once or await request.is_disconnected():
            return
        await anyio.to_thread.run_sync(bus.wait_for, cursor, 0.25)


def _register_command_routes(
    app: FastAPI,
    host: MegaAppHost,
    bus: ShellEventBus,
    *,
    check_session: Any,
    check_mutation: Any,
    run_or_http: Any,
) -> None:
    @app.get("/api/commands")
    def list_commands(sov_shell_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {
            "ok": True,
            "commands": [
                {"name": n, "description": getattr(host.pack.tools.get(n), "description", "")}
                for n in sorted(set(host.handlers) | set(host.pack.tools))
            ],
        }

    @app.post("/api/commands/{command_name}")
    def exec_command(
        command_name: str,
        body: CommandBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        if command_name not in host.handlers and command_name not in host.pack.tools:
            raise HTTPException(status_code=404, detail=f"Unknown command: {command_name}")
        if body.dry_run:
            run_or_http(lambda: host.scopes.validate_call(command_name, body.arguments, body.scope))
            return {
                "ok": True,
                "dry_run": True,
                "command": command_name,
                "scope": body.scope,
                "preview": {"arguments": dict(body.arguments), "lane": body.lane},
            }
        gw = run_or_http(
            lambda: host.call_tool(command_name, body.arguments, scope=body.scope, lane=body.lane)
        )
        return {
            "ok": bool(gw.get("ok")),
            "command": command_name,
            "gateway": gw,
            "status": host.status_snapshot(),
        }


def register_agent_native_routes(
    app: FastAPI,
    host: MegaAppHost,
    bus: ShellEventBus,
    *,
    check_session: Any,
    check_mutation: Any,
    run_or_http: Any,
) -> None:
    """Attach Agent-Native v1.1 Command Bus, SSE Live Sync, shared UI state, and Vault->Codex importer."""
    host.event_bus = bus  # type: ignore[attr-defined]
    _register_command_routes(
        app,
        host,
        bus,
        check_session=check_session,
        check_mutation=check_mutation,
        run_or_http=run_or_http,
    )

    @app.get("/api/ui-state")
    def get_ui_state_route(sov_shell_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {"ok": True, "ui_state": bus.get_ui_state()}

    @app.put("/api/ui-state")
    def put_ui_state_route(
        body: UIStateBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {"ok": True, "ui_state": bus.set_ui_state(body.model_dump(exclude_unset=True))}

    @app.get("/api/events")
    def events_sse(
        request: Request,
        since_seq: int = 0,
        once: bool = False,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        sov_shell_session: str | None = Cookie(default=None),
    ) -> StreamingResponse:
        check_session(sov_shell_session)
        cursor = (
            max(since_seq, int(last_event_id.strip()))
            if last_event_id and last_event_id.strip().isdigit()
            else since_seq
        )
        return StreamingResponse(
            _stream_shell_events(bus, request, cursor, once), media_type="text/event-stream"
        )

    @app.post("/api/vault/works/{work_id}/export-to-codex")
    def export_work_to_codex_route(
        work_id: str,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        res = run_or_http(lambda: import_vault_work_to_codex(host, work_id))
        bus.publish(
            "vault_imported_to_codex",
            command="shell.export_to_codex",
            scope=f"work:{work_id}",
            detail={"story_id": res["story_id"]},
        )
        return res

    from sov_shell.world_sync import register_world_sync_routes

    register_world_sync_routes(
        app, host, bus, check_mutation=check_mutation, run_or_http=run_or_http
    )
