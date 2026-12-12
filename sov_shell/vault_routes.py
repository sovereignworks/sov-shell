"""Authenticated SovereignWorks v2 Unified Vault routes + live Work->Cover->Press binding."""

from __future__ import annotations

import re
from typing import Any

from fastapi import Cookie, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from sov_shell.coach import (
    apply_coach_proposals_atomic,
    build_story_coach_prompt,
    parse_coach_proposals,
)
from sov_shell.host import MegaAppHost
from sov_shell.lifecycle import advance_stage_op, apply_outline_style_op, start_next_draft_op


class WorkPatch(BaseModel):
    patch: dict[str, Any] = Field(default_factory=dict)


class IntentReq(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    active_work_id: str | None = None
    lane: str = "qwen-aule-local"
    history: list[dict[str, str]] = Field(default_factory=list)


def _req_str(data: dict[str, Any], key: str, max_len: int = 200) -> str:
    val = str(data.get(key) or "").strip()
    if not val or len(val) > max_len:
        raise HTTPException(status_code=400, detail=f"invalid_{key}")
    return val


def build_book_brief(bundle: dict[str, Any]) -> dict[str, Any]:
    """Derive a canonical sov.book.brief@1 strictly from the Vault Work object (zero re-typing)."""
    w = bundle["work"]
    world = bundle.get("world") or {}
    authors = w.get("authors") or ["Author"]
    return {
        "schema_version": "sov.book.brief@1",
        "book_id": w["id"],
        "title": w["title"],
        "subtitle": w.get("subtitle") or "",
        "author": " & ".join(authors),
        "genre": world.get("genre") or w.get("doc_type") or "Fiction",
        "blurb": w.get("blurb") or w.get("logline") or w.get("premise") or w["title"],
        "isbn": w.get("isbn") or "",
        "series_name": w.get("series_name") or "",
        "series_number": int(w.get("series_number") or 1),
        "trim_size": w.get("trim_size") or "6x9",
        "paper_type": w.get("paper_stock") or "cream",
        "page_count": int(w.get("estimated_pages") or 24),
        "word_count": int(w.get("word_count") or 0),
    }


def sync_work_cover(
    host: MegaAppHost, work_id: str, *, palette: str | None = None, lane: str = "qwen-aule-local"
) -> dict[str, Any]:
    """Create or update a CoverProject strictly bound to a canonical Vault Work and render 300 DPI files."""
    bundle = host.vault.get_work_bundle(work_id)
    brief = build_book_brief(bundle)
    pid = str(bundle["work"].get("cover_project_id") or "")
    if not pid:
        fmts = (
            ["kdp_ebook", "kdp_paperback", "kdp_hardcover"]
            if brief["page_count"] >= 75
            else ["kdp_ebook", "kdp_paperback"]
        )
        created = host.call_tool(
            "cover.create_project",
            {"brief": brief, "formats": fmts},
            scope="cover:new",
            lane=lane,
        )
        pid = str((created.get("result") or {}).get("project", {}).get("project_id") or "")
        if not pid:
            raise HTTPException(status_code=500, detail="cover_project_create_failed")
        host.vault.update_work(work_id, {"cover_project_id": pid})
    layout_patch: dict[str, Any] = {
        "title": brief["title"],
        "subtitle": brief["subtitle"],
        "author": brief["author"],
        "blurb": brief["blurb"],
        "isbn": brief["isbn"],
        "trim_size": brief["trim_size"],
        "paper_type": brief["paper_type"],
        "page_count": brief["page_count"],
    }
    if palette:
        layout_patch["palette"] = palette
    host.call_tool(
        "cover.update_layout",
        {
            "project_id": pid,
            "patch": layout_patch,
            "regenerate_procedural": bool(palette),
        },
        scope=f"cover:{pid}",
        lane=lane,
    )
    rendered = host.call_tool(
        "cover.render_package",
        {"project_id": pid},
        scope=f"cover:{pid}",
        lane=lane,
    )
    pkg = (rendered.get("result") or {}).get("package") or {}
    files = [
        {
            "name": str(f["path"]).split("/")[-1],
            "url": f"/api/cover-files/{pid}/{str(f['path']).split('/')[-1]}",
            "format": f.get("format"),
        }
        for f in pkg.get("formats", [])
        if f.get("path")
    ]
    return {
        "ok": True,
        "work_id": work_id,
        "cover_project_id": pid,
        "brief": brief,
        "preview_url": f"/api/cover-files/{pid}/kdp_ebook.jpg",
        "files": files,
        "preflight": pkg.get("preflight") or {},
    }


def stage_work_release(
    host: MegaAppHost, work_id: str, *, lane: str = "qwen-aule-local"
) -> dict[str, Any]:
    bundle = host.vault.get_work_bundle(work_id)
    cover = sync_work_cover(host, work_id, lane=lane)
    brief = cover["brief"]
    chapters = [
        {
            "chapter_id": s["id"],
            "number": idx,
            "title": s["title"],
            "markdown": s["prose"] or s["beat_goal"] or s["title"],
            "text": s["prose"] or s["beat_goal"] or s["title"],
            "body": s["prose"] or s["beat_goal"] or s["title"],
        }
        for idx, s in enumerate(bundle["sections"], start=1)
    ] or [
        {
            "chapter_id": "ch_001",
            "number": 1,
            "title": "Chapter 1",
            "markdown": brief["blurb"],
            "text": brief["blurb"],
            "body": brief["blurb"],
        }
    ]
    rel_id = f"rel_{work_id}"
    interior = host.call_tool(
        "publish.compile_interior",
        {"brief": brief, "chapters": chapters},
        scope=f"release:{rel_id}",
        lane=lane,
    )
    updated_brief = (interior.get("result") or {}).get("updated_brief") or brief
    pid = cover["cover_project_id"]
    rendered = host.call_tool(
        "cover.render_package", {"project_id": pid}, scope=f"cover:{pid}", lane=lane
    )
    cover_pkg = (rendered.get("result") or {}).get("package") or {}
    staged = host.call_tool(
        "publish.stage_release",
        {
            "release_id": rel_id,
            "brief": updated_brief,
            "chapters": chapters,
            "cover_package": cover_pkg,
        },
        scope=f"release:{rel_id}",
        lane=lane,
    )
    return {
        "ok": True,
        "release_id": rel_id,
        "changeset_id": staged.get("changeset_id"),
        "cover": cover,
        "staged": staged.get("result"),
    }


def _match_open_work(host: MegaAppHost, low: str) -> dict[str, Any] | None:
    if not any(k in low for k in ("open", "work on", "switch to", "edit")):
        return None
    for w in host.vault.list_works():
        if w["title"].lower() in low:
            return {
                "ok": True,
                "reply": f"Opened '{w['title']}' in your workspace.",
                "action": "open_work",
                "work_id": w["id"],
                "studio": "write",
            }
    return None


def _match_create_work(host: MegaAppHost, raw: str, low: str) -> dict[str, Any] | None:
    m_new = re.match(
        r"^(?:create|start|new)\s+(?:a\s+)?(?:new\s+)?(novel|short story|article|essay)\s+(?:called|titled|named|about)\s+(.+)$",
        low,
    )
    if not m_new:
        return None
    dtype = m_new.group(1).replace(" ", "_")
    title = raw[-len(m_new.group(2)) :].strip(" .\"'")
    bundle = host.vault.create_work(title=title, doc_type=dtype)
    return {
        "ok": True,
        "reply": f"Created {dtype.replace('_', ' ')} '{bundle['work']['title']}' and opened it in Infinite Codex.",
        "action": "open_work",
        "work_id": bundle["work"]["id"],
        "studio": "write",
    }


def _build_coach_prompt_safe(
    host: MegaAppHost, work_id: str | None, raw: str, history: list[dict[str, str]]
) -> str:
    if not work_id:
        return raw
    try:
        return build_story_coach_prompt(host.vault.get_work_bundle(work_id), raw, history=history)
    except KeyError:
        return raw


def _handle_vault_intent(host: MegaAppHost, req: IntentReq) -> dict[str, Any]:
    raw = req.prompt.strip()
    low = raw.lower()
    if low in ("undo", "undo that", "undo last"):
        res = host.vault.undo()
        return {
            "ok": True,
            "reply": res.get("summary") or "Undone.",
            "action": "refresh",
            "undo": res,
        }
    if low in ("redo", "redo that"):
        res = host.vault.redo()
        return {
            "ok": True,
            "reply": res.get("summary") or "Redone.",
            "action": "refresh",
            "redo": res,
        }
    if created := _match_create_work(host, raw, low):
        return created
    if (
        req.active_work_id
        and "cover" in low
        and any(k in low for k in ("design", "open", "sync", "render", "show", "make"))
    ):
        cov = sync_work_cover(host, req.active_work_id, lane=req.lane)
        return {
            "ok": True,
            "reply": f"Opened Cover Studio bound to '{cov['brief']['title']}' ({cov['brief']['page_count']} pages) and rendered 300 DPI proofs.",
            "action": "switch_studio",
            "studio": "cover",
            "cover": cov,
        }
    if req.active_work_id and ("milestone" in low or "save draft" in low):
        name = raw.split(":", 1)[1].strip() if ":" in raw else "Saved Draft"
        ms = host.vault.save_milestone(req.active_work_id, name=name)
        return {
            "ok": True,
            "reply": f"Saved draft milestone '{ms['name']}' ({ms['word_count']} words).",
            "action": "refresh",
            "milestone": ms,
        }
    if opened := _match_open_work(host, low):
        return opened
    res = host.handle_prompt(
        _build_coach_prompt_safe(host, req.active_work_id, raw, req.history), lane=req.lane
    )
    clean_md, proposals = parse_coach_proposals(str(res.get("reply") or "Done."))
    return {
        "ok": True,
        "reply": clean_md,
        "proposals": proposals,
        "model": str(res.get("model") or req.lane),
        "action": "refresh",
        "assistant": res,
    }


def _register_vault_crud_routes(
    app: FastAPI, host: MegaAppHost, check_session: Any, check_mutation: Any, run_or_http: Any
) -> None:
    @app.get("/api/vault/home")
    def vault_home(sov_shell_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {
            "ok": True,
            "author": host.vault.get_author_profile(),
            "works": host.vault.list_works(),
            "worlds": host.vault.list_worlds(),
            "status": host.status_snapshot(),
        }

    @app.post("/api/vault/author")
    def vault_author(
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "author": host.vault.update_author_profile(
                pen_name=_req_str(body, "pen_name", 120),
                bio=str(body.get("bio") or ""),
                co_authors=list(body.get("co_authors") or []),
            ),
        }

    @app.post("/api/vault/works")
    def vault_create_work(
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "bundle": host.vault.create_work(
                title=_req_str(body, "title"),
                doc_type=str(body.get("doc_type") or "novel"),
                world_id=body.get("world_id"),
                premise=str(body.get("premise") or ""),
                authors=body.get("authors"),
                target_words=body.get("target_words"),
            ),
        }

    @app.get("/api/vault/works/{work_id}")
    def vault_get_work(
        work_id: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {"ok": True, "bundle": run_or_http(lambda: host.vault.get_work_bundle(work_id))}

    @app.patch("/api/vault/works/{work_id}")
    def vault_patch_work(
        work_id: str,
        body: WorkPatch,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        bundle = run_or_http(lambda: host.vault.update_work(work_id, body.patch))
        cover_sync = (
            sync_work_cover(host, work_id) if bundle["work"].get("cover_project_id") else None
        )
        return {"ok": True, "bundle": bundle, "cover_sync": cover_sync}


def _register_vault_section_routes(
    app: FastAPI, host: MegaAppHost, check_mutation: Any, run_or_http: Any
) -> None:
    @app.post("/api/vault/works/{work_id}/sections")
    def vault_add_section(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        sw = body.get("swain")
        sec = run_or_http(
            lambda: host.vault.add_section(
                work_id,
                title=_req_str(body, "title"),
                beat_goal=str(body.get("beat_goal") or ""),
                pov=str(body.get("pov") or ""),
                location=str(body.get("location") or ""),
                timeline_date=str(body.get("timeline_date") or ""),
                prose=str(body.get("prose") or ""),
                act_title=str(body.get("act_title") or "Act I"),
                chapter_title=str(body.get("chapter_title") or "Chapter 1"),
                beat_type=str(body.get("beat_type") or "scene"),
                swain=sw if isinstance(sw, dict) else None,
            )
        )
        return {"ok": True, "section": sec, "bundle": host.vault.get_work_bundle(work_id)}

    @app.patch("/api/vault/sections/{section_id}")
    def vault_patch_section(
        section_id: str,
        body: WorkPatch,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        sec = run_or_http(lambda: host.vault.update_section(section_id, body.patch))
        return {"ok": True, "section": sec, "bundle": host.vault.get_work_bundle(sec["work_id"])}

    @app.delete("/api/vault/sections/{section_id}")
    def vault_archive_section(
        section_id: str,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            **run_or_http(lambda: host.vault.archive_section_to_scrapbook(section_id)),
        }


def _register_vault_world_and_history_routes(
    app: FastAPI, host: MegaAppHost, check_mutation: Any, run_or_http: Any
) -> None:
    @app.post("/api/vault/worlds/{world_id}/entries")
    def vault_add_entry(
        world_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "entry": run_or_http(
                lambda: host.vault.add_world_entry(
                    world_id,
                    truth_mode=str(body.get("truth_mode") or "fictional_canon"),
                    entry_type=str(body.get("entry_type") or "character"),
                    name=_req_str(body, "name", 160),
                    summary=str(body.get("summary") or ""),
                    timeline_date=str(body.get("timeline_date") or ""),
                    sources=list(body.get("sources") or []),
                )
            ),
        }

    @app.delete("/api/vault/entries/{entry_id}")
    def vault_archive_entry(
        entry_id: str,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {"ok": True, **run_or_http(lambda: host.vault.archive_entry_to_scrapbook(entry_id))}

    @app.post("/api/vault/works/{work_id}/milestones")
    def vault_save_milestone(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        ms = run_or_http(
            lambda: host.vault.save_milestone(
                work_id, name=_req_str(body, "name", 120), note=str(body.get("note") or "")
            )
        )
        return {"ok": True, "milestone": ms, "bundle": host.vault.get_work_bundle(work_id)}

    @app.post("/api/vault/works/{work_id}/milestones/{milestone_id}/restore")
    def vault_restore_milestone(
        work_id: str,
        milestone_id: str,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "bundle": run_or_http(lambda: host.vault.restore_milestone(work_id, milestone_id)),
        }

    @app.post("/api/vault/works/{work_id}/scrapbook")
    def vault_add_scrap(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        item = host.vault.add_scrapbook_item(
            work_id=work_id,
            kind=str(body.get("kind") or "idea"),
            title=_req_str(body, "title", 160),
            content=str(body.get("content") or ""),
            source_ref=str(body.get("source_ref") or ""),
        )
        return {"ok": True, "item": item, "bundle": host.vault.get_work_bundle(work_id)}


def _register_vault_studio_routes(
    app: FastAPI, host: MegaAppHost, check_mutation: Any, run_or_http: Any
) -> None:
    @app.post("/api/vault/works/{work_id}/cover/sync")
    def vault_cover_sync(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return run_or_http(
            lambda: sync_work_cover(
                host,
                work_id,
                palette=body.get("palette"),
                lane=str(body.get("lane") or "qwen-aule-local"),
            )
        )

    @app.post("/api/vault/works/{work_id}/publish/stage")
    def vault_publish_stage(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return run_or_http(
            lambda: stage_work_release(
                host, work_id, lane=str(body.get("lane") or "qwen-aule-local")
            )
        )

    @app.post("/api/vault/works/{work_id}/publish/request")
    def vault_publish_request(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        lane = str(body.get("lane") or "qwen-aule-local")
        staged = run_or_http(lambda: stage_work_release(host, work_id, lane=lane))
        gw = host.call_tool(
            "publish.assemble_release",
            {
                "release_id": staged["release_id"],
                "expected_changeset_id": staged["changeset_id"],
            },
            scope=f"release:{staged['release_id']}",
            lane=lane,
        )
        return {"ok": True, "gateway": gw, "status": host.status_snapshot()}

    @app.post("/api/vault/undo")
    def vault_undo(
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return host.vault.undo()

    @app.post("/api/vault/redo")
    def vault_redo(
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return host.vault.redo()

    @app.post("/api/vault/works/{work_id}/outline/apply")
    def vault_apply_outline(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        style = _req_str(body, "style", 64)
        return {
            "ok": True,
            "bundle": run_or_http(
                lambda: apply_outline_style_op(
                    host.vault, work_id, style, seed_beats=bool(body.get("seed_beats", True))
                )
            ),
        }

    @app.post("/api/vault/works/{work_id}/stage/advance")
    def vault_advance_stage(
        work_id: str,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {"ok": True, "bundle": run_or_http(lambda: advance_stage_op(host.vault, work_id))}

    @app.post("/api/vault/works/{work_id}/drafts/next")
    def vault_next_draft(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "bundle": run_or_http(
                lambda: start_next_draft_op(
                    host.vault,
                    work_id,
                    return_to=str(body.get("return_to") or "planning"),
                    note=str(body.get("note") or ""),
                )
            ),
        }

    @app.post("/api/vault/works/{work_id}/proposals/apply")
    def vault_apply_proposals(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        items = body.get("proposals")
        if not isinstance(items, list):
            single = body.get("proposal")
            items = [single] if isinstance(single, dict) else []
        if not items:
            raise HTTPException(status_code=400, detail="missing_proposals")

        return {
            "ok": True,
            "bundle": run_or_http(lambda: apply_coach_proposals_atomic(host.vault, work_id, items)),
        }

    @app.post("/api/vault/intent")
    def vault_intent(
        body: IntentReq,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return run_or_http(lambda: _handle_vault_intent(host, body))


def register_vault_routes(
    app: FastAPI,
    host: MegaAppHost,
    *,
    check_session: Any,
    check_mutation: Any,
    run_or_http: Any,
) -> None:
    """Attach canonical SovereignWorks v2 Unified Vault endpoints onto the FastAPI app."""
    _register_vault_crud_routes(app, host, check_session, check_mutation, run_or_http)
    _register_vault_section_routes(app, host, check_mutation, run_or_http)
    _register_vault_world_and_history_routes(app, host, check_mutation, run_or_http)
    _register_vault_studio_routes(app, host, check_mutation, run_or_http)
