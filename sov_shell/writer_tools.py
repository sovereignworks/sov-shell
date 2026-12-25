"""Writer self-service tools: per-scene version history & restore."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Cookie, FastAPI, Header, HTTPException
from pydantic import BaseModel

from sov_shell.host import MegaAppHost
from sov_shell.vault_schema import count_words


class RestoreVersionBody(BaseModel):
    version_id: str


def _snap_entry(
    raw: dict[str, Any], *, version_id: str, created_at: str, summary: str
) -> dict[str, Any]:
    sw = json.loads(raw.get("swain_json") or "{}") if isinstance(raw.get("swain_json"), str) else {}
    seq_prose = "" if sw.get("no_sequel") else str(sw.get("sequel_prose") or "")
    prose = str(raw.get("prose") or "")
    return {
        "version_id": version_id,
        "created_at": created_at,
        "summary": summary,
        "title": str(raw.get("title") or ""),
        "prose": prose,
        "sequel_prose": seq_prose,
        "word_count": count_words(prose) + count_words(seq_prose),
    }


def _dedupe_versions(
    items: list[dict[str, Any]], cur_sig: tuple[str, str, str]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        sig = (item["title"], item["prose"], item["sequel_prose"])
        if out and (out[-1]["title"], out[-1]["prose"], out[-1]["sequel_prose"]) == sig:
            continue
        out.append({**item, "is_current": len(out) == 0 and sig == cur_sig})
        if len(out) >= 50:
            break
    return out


def _collect_undo_snapshots(
    rows: list[Any], section_id: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    items: list[dict[str, Any]] = []
    earliest_before: dict[str, Any] | None = None
    for row in rows:
        ops = [
            op
            for op in json.loads(row["ops_json"] or "[]")
            if op.get("table") == "sections" and op.get("row_id") == section_id
        ]
        for op in ops:
            if isinstance(op.get("after"), dict):
                items.append(
                    _snap_entry(
                        op["after"],
                        version_id=f"u:{row['seq']}:after",
                        created_at=str(row["created_at"]),
                        summary=str(row["summary"] or "Saved edit"),
                    )
                )
            if isinstance(op.get("before"), dict):
                b = op["before"]
                earliest_before = _snap_entry(
                    b,
                    version_id=f"u:{row['seq']}:before",
                    created_at=str(b.get("updated_at") or b.get("created_at") or row["created_at"]),
                    summary="Original version",
                )
    return items, earliest_before


def list_section_history(vault: Any, section_id: str) -> list[dict[str, Any]]:
    """Return newest-first saved versions for one section derived from vault_undo."""
    with vault._lock:
        cur = vault._raw_row("sections", section_id)
        if not cur:
            raise KeyError(f"section_not_found:{section_id}")
        cur_item = _snap_entry(
            cur,
            version_id="current",
            created_at=str(cur.get("updated_at") or cur.get("created_at") or ""),
            summary="Current version",
        )
        rows = vault._conn.execute(
            "SELECT seq, summary, ops_json, created_at FROM vault_undo WHERE scope=? ORDER BY seq DESC",
            (f"work:{cur['work_id']}",),
        ).fetchall()
    undo_items, earliest_before = _collect_undo_snapshots(rows, section_id)
    raw_items = [cur_item, *undo_items]
    if earliest_before is not None:
        raw_items.append(earliest_before)
    cur_sig = (cur_item["title"], cur_item["prose"], cur_item["sequel_prose"])
    return _dedupe_versions(raw_items, cur_sig)


def restore_section_version(vault: Any, section_id: str, version_id: str) -> dict[str, Any]:
    """Restore an older version of one section (current text is preserved in history)."""
    with vault._lock:
        versions = list_section_history(vault, section_id)
        target = next((v for v in versions if v["version_id"] == version_id), None)
        if target is None or version_id == "current":
            raise KeyError(f"version_not_found:{version_id}")
        cur = vault._raw_row("sections", section_id)
        if not cur:
            raise KeyError(f"section_not_found:{section_id}")
        sw = (
            json.loads(cur.get("swain_json") or "{}")
            if isinstance(cur.get("swain_json"), str)
            else {}
        )
        sw["sequel_prose"] = target["sequel_prose"]
        return vault.update_section(
            section_id, {"title": target["title"], "prose": target["prose"], "swain": sw}
        )


def register_writer_tools_routes(
    app: FastAPI,
    host: MegaAppHost,
    *,
    check_session: Any,
    check_mutation: Any,
    run_or_http: Any,
) -> None:
    """Attach self-serve scene history & restore routes."""

    @app.get("/api/vault/sections/{section_id}/history")
    def section_history_route(
        section_id: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        versions = run_or_http(lambda: list_section_history(host.vault, section_id))
        return {"ok": True, "section_id": section_id, "versions": versions}

    @app.post("/api/vault/sections/{section_id}/history/restore")
    def section_history_restore_route(
        section_id: str,
        body: RestoreVersionBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        if not body.version_id.strip():
            raise HTTPException(status_code=400, detail="invalid_version_id")
        sec = run_or_http(
            lambda: restore_section_version(host.vault, section_id, body.version_id.strip())
        )
        if (bus := getattr(app.state, "event_bus", None)) is not None:
            bus.publish(
                "section_updated",
                command="vault.restore_section_version",
                scope=f"work:{sec['work_id']}",
                detail={
                    "section_id": section_id,
                    "version": sec.get("version", ""),
                    "updated_at": sec.get("updated_at", ""),
                },
            )
        return {"ok": True, "section": sec, "bundle": host.vault.get_work_bundle(sec["work_id"])}
