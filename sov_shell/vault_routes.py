"""Authenticated SovereignWorks v2 Unified Vault routes + live Work->Cover->Press binding."""

from __future__ import annotations

import os
import re
from typing import Any

from fastapi import Cookie, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from sov_shell.coach import (
    apply_coach_proposals_atomic,
    build_story_coach_prompt,
    parse_coach_proposals,
    work_revision,
)
from sov_shell.host import MegaAppHost
from sov_shell.lifecycle import advance_stage_op, apply_outline_style_op, start_next_draft_op
from sov_shell.vault_schema import update_section_checked


class WorkPatch(BaseModel):
    patch: dict[str, Any] = Field(default_factory=dict)
    expected_version: str | None = None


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


def _append_chapter_chunk(
    chapters: list[dict[str, Any]], ch_title: str, sec_id: str, text: str
) -> None:
    if chapters and chapters[-1]["title"] == ch_title:
        chapters[-1]["markdown"] += f"\n\n***\n\n{text}"
    else:
        chapters.append(
            {
                "chapter_id": sec_id,
                "number": len(chapters) + 1,
                "title": ch_title,
                "markdown": text,
            }
        )


def _resolve_sequel_chapter(swain: dict[str, Any], ch_title: str, next_num: int) -> str:
    seq_ch = str(swain.get("sequel_chapter_title") or "").strip() or f"Chapter {next_num}"
    if seq_ch.lower() == ch_title.lower():
        cand = f"Chapter {next_num}"
        return f"Chapter {next_num + 1}" if cand.lower() == ch_title.lower() else cand
    return seq_ch


def _add_section_to_chapters(chapters: list[dict[str, Any]], sec: dict[str, Any]) -> None:
    if not bool(sec.get("include_in_edition", 1)):
        return
    prose = str(sec.get("prose") or "").strip()
    raw_swain = sec.get("swain")
    swain: dict[str, Any] = raw_swain if isinstance(raw_swain, dict) else {}
    seq_prose = "" if swain.get("no_sequel") else str(swain.get("sequel_prose") or "").strip()
    if not (prose or seq_prose):
        return
    explicit_ch = str(sec.get("chapter_title") or "").strip()
    ch_title = explicit_ch or (chapters[-1]["title"] if chapters else "Chapter 1")
    if prose and seq_prose and swain.get("chapter_break_before_sequel"):
        _append_chapter_chunk(chapters, ch_title, str(sec["id"]), prose)
        seq_ch = _resolve_sequel_chapter(swain, ch_title, len(chapters) + 1)
        _append_chapter_chunk(chapters, seq_ch, f"{sec['id']}_seq", seq_prose)
        return
    _append_chapter_chunk(
        chapters, ch_title, str(sec["id"]), "\n\n".join(p for p in (prose, seq_prose) if p)
    )


def _build_reader_chapters(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group drafted prose scenes sequentially by Stage-5 chapter_title; support cliffhanger split before Sequel."""
    chapters: list[dict[str, Any]] = []
    for sec in sections:
        _add_section_to_chapters(chapters, sec)
    return chapters


def sync_work_cover(
    host: MegaAppHost,
    work_id: str,
    *,
    palette: str | None = None,
    lane: str = "qwen-aule-local",
    brief_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or update a CoverProject strictly bound to a canonical Vault Work and render 300 DPI files."""
    bundle = host.vault.get_work_bundle(work_id)
    brief = {**build_book_brief(bundle), **(brief_override or {})}
    pid = str(bundle["work"].get("cover_project_id") or "")
    if not pid:
        created = host.call_tool(
            "cover.create_project",
            {
                "brief": brief,
                "formats": (
                    ["kdp_ebook", "kdp_paperback", "kdp_hardcover"]
                    if brief["page_count"] >= 75
                    else ["kdp_ebook", "kdp_paperback"]
                ),
            },
            scope="cover:new",
            lane=lane,
        )
        pid = str((created.get("result") or {}).get("project", {}).get("project_id") or "")
        if not pid:
            raise HTTPException(status_code=500, detail="cover_project_create_failed")
        host.vault.update_work(work_id, {"cover_project_id": pid})
    host.call_tool(
        "cover.update_brief",
        {"project_id": pid, "patch": brief},
        scope=f"cover:{pid}",
        lane=lane,
    )
    if palette:
        host.call_tool(
            "cover.update_layout",
            {"project_id": pid, "patch": {"palette": palette}, "regenerate_procedural": True},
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
    return {
        "ok": True,
        "work_id": work_id,
        "cover_project_id": pid,
        "brief": brief,
        "package": pkg,
        "preview_url": f"/api/cover-files/{pid}/kdp_ebook.jpg",
        "files": [
            {
                "name": str(f["path"]).split("/")[-1],
                "url": f"/api/cover-files/{pid}/{str(f['path']).split('/')[-1]}",
                "format": f.get("format"),
            }
            for f in pkg.get("formats", [])
            if f.get("path")
        ],
        "preflight": pkg.get("preflight") or {},
    }


def stage_work_release(
    host: MegaAppHost, work_id: str, *, lane: str = "qwen-aule-local"
) -> dict[str, Any]:
    bundle = host.vault.get_work_bundle(work_id)
    brief, rel_id, chapters = (
        build_book_brief(bundle),
        f"rel_{work_id}",
        _build_reader_chapters(bundle["sections"]),
    )
    if not chapters:
        return {
            "ok": False,
            "status": "blocked",
            "blockers": ["No drafted prose scenes available for reader edition."],
            "release_id": rel_id,
        }
    interior = host.call_tool(
        "publish.compile_interior",
        {"brief": brief, "chapters": chapters},
        scope=f"release:{rel_id}",
        lane=lane,
    )
    updated_brief = (interior.get("result") or {}).get("updated_brief") or brief
    cover = sync_work_cover(host, work_id, lane=lane, brief_override=updated_brief)
    staged = host.call_tool(
        "publish.stage_release",
        {
            "release_id": rel_id,
            "brief": updated_brief,
            "chapters": chapters,
            "cover_package": cover.get("package") or {},
        },
        scope=f"release:{rel_id}",
        lane=lane,
    )
    st_res = staged.get("result") or {}
    val = st_res.get("validation") or {}
    return {
        "ok": bool(val.get("passed")),
        "status": "ready_for_review" if val.get("passed") else "blocked",
        "blockers": [
            str(c.get("detail") or c.get("name")) for c in val.get("checks", []) if not c.get("ok")
        ],
        "release_id": rel_id,
        "changeset_id": staged.get("changeset_id"),
        "cover": cover,
        "staged": st_res,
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
        bundle = host.vault.get_work_bundle(work_id)
        wid = str(bundle["work"].get("world_id") or "")
        return build_story_coach_prompt(
            bundle,
            raw,
            history=history,
            state=host.state,
            expert_id=host.pack.expert_id,
            memory_scopes=(f"work:{work_id}", f"world:{wid}") if wid else (f"work:{work_id}",),
            active_section_id=(
                bus.get_ui_state().get("selected_section_id")
                if (bus := getattr(host, "event_bus", None))
                else None
            ),
        )
    except KeyError:
        return raw


def _work_base_revision(host: MegaAppHost, work_id: str | None) -> str:
    try:
        return work_revision(host.vault.get_work_bundle(work_id)) if work_id else ""
    except KeyError:
        return ""


def _handle_undo_intent(
    host: MegaAppHost, low: str, work_scope: str | None
) -> dict[str, Any] | None:
    if low in ("undo", "undo that", "undo last"):
        key, res = "undo", host.vault.undo(scope=work_scope)
    elif low in ("redo", "redo that"):
        key, res = "redo", host.vault.redo(scope=work_scope)
    else:
        return None
    return {
        "ok": bool(res.get("ok")),
        "reply": res.get("summary") or res.get("message") or f"{key.title()} complete.",
        "action": "refresh",
        key: res,
    }


def _handle_work_shortcut(
    host: MegaAppHost, req: IntentReq, raw: str, low: str
) -> dict[str, Any] | None:
    if not req.active_work_id:
        return None
    if "cover" in low and any(
        k in low for k in ("design", "open", "sync", "render", "show", "make")
    ):
        cov = sync_work_cover(host, req.active_work_id, lane=req.lane)
        return {
            "ok": True,
            "reply": f"Opened Cover Studio bound to '{cov['brief']['title']}' ({cov['brief']['page_count']} pages) and rendered 300 DPI proofs.",
            "action": "switch_studio",
            "studio": "cover",
            "cover": cov,
        }
    if "milestone" in low or "save draft" in low:
        name = raw.split(":", 1)[1].strip() if ":" in raw else "Saved Draft"
        ms = host.vault.save_milestone(req.active_work_id, name=name)
        return {
            "ok": True,
            "reply": f"Saved draft milestone '{ms['name']}' ({ms['word_count']} words).",
            "action": "refresh",
            "milestone": ms,
        }
    return None


def _handle_vault_intent(host: MegaAppHost, req: IntentReq) -> dict[str, Any]:
    raw, work_scope = (
        req.prompt.strip(),
        (f"work:{req.active_work_id}" if req.active_work_id else None),
    )
    low = raw.lower()
    for match_fn in (
        lambda: _handle_undo_intent(host, low, work_scope),
        lambda: _match_create_work(host, raw, low),
        lambda: _handle_work_shortcut(host, req, raw, low),
        lambda: _match_open_work(host, low),
    ):
        if (shortcut := match_fn()) is not None:
            return shortcut
    base_rev = _work_base_revision(host, req.active_work_id)
    res = host.handle_prompt(
        _build_coach_prompt_safe(host, req.active_work_id, raw, req.history),
        scope=work_scope or "",
        lane=req.lane,
    )
    clean_md, proposals = parse_coach_proposals(str(res.get("reply") or "Done."))
    if req.active_work_id:
        proposals = [
            {**p, "work_id": req.active_work_id, "base_revision": base_rev} for p in proposals
        ]
    return {
        "ok": True,
        "reply": clean_md,
        "proposals": proposals,
        "model": str(res.get("model") or req.lane),
        "action": "refresh",
        "assistant": res,
    }


def _is_operator_request(request: Request) -> bool:
    raw = os.environ.get("SOV_SHELL_OPERATOR_USERS", "")
    ops = {u.strip().lower() for u in raw.split(",") if u.strip()}
    hdr = os.environ.get("SOV_SHELL_TRUSTED_IDENTITY_HEADER", "").strip()
    return bool(ops and hdr and (request.headers.get(hdr) or "").strip().lower() in ops)


def _register_vault_crud_routes(
    app: FastAPI, host: MegaAppHost, check_session: Any, check_mutation: Any, run_or_http: Any
) -> None:
    @app.get("/api/vault/home")
    def vault_home(
        request: Request, sov_shell_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {
            "ok": True,
            "is_operator": _is_operator_request(request),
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
        return {
            "ok": True,
            "bundle": bundle,
            "cover_sync": sync_work_cover(host, work_id)
            if bundle["work"].get("cover_project_id")
            else None,
        }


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
                chapter_title=str(body.get("chapter_title") or ""),
                beat_type=str(body.get("beat_type") or "scene"),
                swain=body["swain"] if isinstance(body.get("swain"), dict) else None,
                include_in_edition=bool(body.get("include_in_edition", True)),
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
        sec, conflict = run_or_http(
            lambda: update_section_checked(
                host.vault, section_id, body.patch, body.expected_version
            )
        )
        if conflict is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "section_conflict",
                    "message": "This scene was changed in another window. Both versions are kept — choose how to combine them.",
                    "current_version": conflict.get("version", ""),
                    "server_section": conflict,
                },
            )
        if (bus := getattr(app.state, "event_bus", None)) is not None:
            bus.publish(
                "section_updated",
                command="vault.update_section",
                scope=f"work:{sec['work_id']}",
                detail={
                    "section_id": section_id,
                    "version": sec.get("version", ""),
                    "updated_at": sec.get("updated_at", ""),
                },
            )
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
                    status=str(body.get("status") or "active"),
                    valid_from=str(body.get("valid_from") or ""),
                    valid_until=str(body.get("valid_until") or ""),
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


def _opt_work_scope(body: dict[str, Any] | None, work_id: str | None) -> str | None:
    return (
        f"work:{wid}"
        if (wid := work_id or (str(body.get("work_id") or "") if isinstance(body, dict) else ""))
        else None
    )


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
        if not staged.get("ok"):
            return {
                "ok": False,
                "status": "blocked",
                "blockers": staged.get("blockers") or [],
                "staged": staged,
            }
        gw = host.call_tool(
            "publish.assemble_release",
            {"release_id": staged["release_id"], "expected_changeset_id": staged["changeset_id"]},
            scope=f"release:{staged['release_id']}",
            lane=lane,
        )
        return {"ok": True, "gateway": gw, "status": host.status_snapshot()}

    @app.post("/api/vault/undo")
    def vault_undo(
        body: dict[str, Any] | None = None,
        work_id: str | None = None,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return host.vault.undo(scope=_opt_work_scope(body, work_id))

    @app.post("/api/vault/redo")
    def vault_redo(
        body: dict[str, Any] | None = None,
        work_id: str | None = None,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return host.vault.redo(scope=_opt_work_scope(body, work_id))


def _register_vault_lifecycle_routes(
    app: FastAPI, host: MegaAppHost, check_mutation: Any, run_or_http: Any
) -> None:
    @app.post("/api/vault/works/{work_id}/outline/apply")
    def vault_apply_outline(
        work_id: str,
        body: dict[str, Any],
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
        return {
            "ok": True,
            "bundle": run_or_http(
                lambda: apply_outline_style_op(
                    host.vault,
                    work_id,
                    _req_str(body, "style", 64),
                    seed_beats=bool(body.get("seed_beats", True)),
                    target_slots=int(body.get("target_slots") or 0),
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
        raw_items = body.get("proposals")
        items = (
            raw_items
            if isinstance(raw_items, list)
            else ([body["proposal"]] if isinstance(body.get("proposal"), dict) else [])
        )
        if not items:
            raise HTTPException(status_code=400, detail="missing_proposals")
        exp_rev = str(body.get("expected_revision") or body.get("base_revision") or "") or None
        return {
            "ok": True,
            "bundle": run_or_http(
                lambda: apply_coach_proposals_atomic(
                    host.vault, work_id, items, expected_revision=exp_rev, host=host
                )
            ),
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
    _register_vault_lifecycle_routes(app, host, check_mutation, run_or_http)
