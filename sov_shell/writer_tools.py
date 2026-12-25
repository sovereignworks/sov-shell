"""Writer self-service tools: per-scene version history, restore, and .docx story export."""

from __future__ import annotations

import io
import json
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape as _xesc

from fastapi import Cookie, FastAPI, Header
from fastapi.responses import Response
from pydantic import BaseModel, Field

from sov_shell.host import MegaAppHost
from sov_shell.vault_routes import _build_reader_chapters
from sov_shell.vault_schema import count_words

_INLINE_RE = re.compile(r"(\*\*\*[^*\n]+?\*\*\*|\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|_[^_\n]+?_)")
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_DOCX_STATIC = {
    "[Content_Types].xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    ),
    "_rels/.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    ),
    "word/_rels/document.xml.rels": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    ),
    "word/styles.xml": (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles {_W_NS}>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
        '<w:rPr><w:rFonts w:ascii="Georgia" w:hAnsi="Georgia"/><w:sz w:val="24"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/>'
        '<w:pPr><w:jc w:val="center"/><w:spacing w:after="240"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="44"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        '<w:pPr><w:spacing w:before="360" w:after="200"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>'
        "</w:styles>"
    ),
}


class RestoreVersionBody(BaseModel):
    version_id: str = Field(min_length=1, max_length=64)


def _snap_entry(
    raw: dict[str, Any], version_id: str, created_at: str, summary: str
) -> dict[str, Any]:
    sw = json.loads(raw.get("swain_json") or "{}") if isinstance(raw.get("swain_json"), str) else {}
    prose, seq_prose = (
        str(raw.get("prose") or ""),
        "" if sw.get("no_sequel") else str(sw.get("sequel_prose") or ""),
    )
    return {
        "version_id": version_id,
        "created_at": created_at,
        "summary": summary,
        "title": str(raw.get("title") or ""),
        "prose": prose,
        "sequel_prose": seq_prose,
        "word_count": count_words(prose) + count_words(seq_prose),
    }


def _collect_undo_snapshots(
    rows: list[Any], section_id: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    items, earliest = [], None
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
                        f"u:{row['seq']}:after",
                        str(row["created_at"]),
                        str(row["summary"] or "Saved edit"),
                    )
                )
            if isinstance(op.get("before"), dict):
                b = op["before"]
                earliest = _snap_entry(
                    b,
                    f"u:{row['seq']}:before",
                    str(b.get("updated_at") or b.get("created_at") or row["created_at"]),
                    "Original version",
                )
    return items, earliest


def list_section_history(vault: Any, section_id: str) -> list[dict[str, Any]]:
    """Return newest-first deduplicated saved versions for one section derived from vault_undo."""
    with vault._lock:
        if not (cur := vault._raw_row("sections", section_id)):
            raise KeyError(f"section_not_found:{section_id}")
        rows = vault._conn.execute(
            "SELECT seq, summary, ops_json, created_at FROM vault_undo WHERE scope=? ORDER BY seq DESC",
            (f"work:{cur['work_id']}",),
        ).fetchall()
    cur_item = _snap_entry(
        cur,
        "current",
        str(cur.get("updated_at") or cur.get("created_at") or ""),
        "Current version",
    )
    undo_items, earliest = _collect_undo_snapshots(rows, section_id)
    out: list[dict[str, Any]] = []
    for item in [cur_item, *undo_items, *([earliest] if earliest is not None else [])]:
        sig = (item["title"], item["prose"], item["sequel_prose"])
        if not (out and (out[-1]["title"], out[-1]["prose"], out[-1]["sequel_prose"]) == sig):
            out.append({**item, "is_current": len(out) == 0})
        if len(out) >= 50:
            break
    return out


def restore_section_version(vault: Any, section_id: str, version_id: str) -> dict[str, Any]:
    """Restore an older version of one section (current text is preserved in history)."""
    with vault._lock:
        target = next(
            (v for v in list_section_history(vault, section_id) if v["version_id"] == version_id),
            None,
        )
        if target is None or version_id == "current":
            raise KeyError(f"version_not_found:{version_id}")
        cur = vault._raw_row("sections", section_id) or {}
        sw = json.loads(cur.get("swain_json") or "{}")
        sw["sequel_prose"] = target["sequel_prose"]
        return vault.update_section(
            section_id, {"title": target["title"], "prose": target["prose"], "swain": sw}
        )


def _docx_run(tok: str) -> str:
    rpr, inner = (
        ("<w:rPr><w:b/><w:i/></w:rPr>", tok[3:-3])
        if len(tok) > 6 and tok.startswith("***") and tok.endswith("***")
        else ("<w:rPr><w:b/></w:rPr>", tok[2:-2])
        if len(tok) > 4 and tok.startswith("**") and tok.endswith("**")
        else ("<w:rPr><w:i/></w:rPr>", tok[1:-1])
        if len(tok) > 2 and tok[0] == tok[-1] and tok[0] in ("*", "_")
        else ("", tok)
    )
    return f'<w:r>{rpr}<w:t xml:space="preserve">{_xesc(inner)}</w:t></w:r>'


def _docx_block(block: str) -> str:
    clean = block.strip()
    if clean in ("***", "* * *", "---"):
        return '<w:p><w:pPr><w:jc w:val="center"/></w:pPr><w:r><w:t>• • •</w:t></w:r></w:p>'
    return f'<w:p><w:pPr><w:spacing w:after="160"/></w:pPr>{"".join(_docx_run(t) for t in _INLINE_RE.split(clean) if t)}</w:p>'


def build_story_docx(bundle: dict[str, Any]) -> bytes:
    """Export an entire Vault work bundle as a standards-compliant .docx archive with chapters and italics."""
    work = bundle["work"]
    paras = [
        f'<w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>{_xesc(str(work["title"]))}</w:t></w:r></w:p>',
        f'<w:p><w:pPr><w:jc w:val="center"/><w:spacing w:after="360"/></w:pPr><w:r><w:rPr><w:i/></w:rPr><w:t>{_xesc(" & ".join(work.get("authors") or ["A. Writer"]))}</w:t></w:r></w:p>',
    ]
    secs = [
        {**s, "chapter_title": s["title"]}
        if not (s.get("chapter_title") or "").strip()
        and str(s.get("title") or "").lower().startswith("chapter ")
        else s
        for s in (bundle.get("sections") or [])
    ]
    for idx, ch in enumerate(_build_reader_chapters(secs)):
        paras.append(
            f'<w:p><w:pPr><w:pStyle w:val="Heading1"/>{"<w:pageBreakBefore/>" if idx > 0 else ""}</w:pPr><w:r><w:t>{_xesc(str(ch["title"]))}</w:t></w:r></w:p>'
        )
        paras.extend(
            _docx_block(b)
            for b in re.split(r"\n\s*\n", str(ch.get("markdown") or "").strip())
            if b.strip()
        )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in {
            **_DOCX_STATIC,
            "word/document.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {_W_NS}><w:body>{"".join(paras)}<w:sectPr/></w:body></w:document>',
        }.items():
            zf.writestr(name, content)
    return buf.getvalue()


def register_writer_tools_routes(
    app: FastAPI, host: MegaAppHost, *, check_session: Any, check_mutation: Any, run_or_http: Any
) -> None:
    """Attach self-serve scene history, restore, and .docx story export routes."""

    @app.get("/api/vault/sections/{section_id}/history")
    def section_history_route(
        section_id: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        check_session(sov_shell_session)
        return {
            "ok": True,
            "section_id": section_id,
            "versions": run_or_http(lambda: list_section_history(host.vault, section_id)),
        }

    @app.post("/api/vault/sections/{section_id}/history/restore")
    def section_history_restore_route(
        section_id: str,
        body: RestoreVersionBody,
        sov_shell_session: str | None = Cookie(default=None),
        x_sov_shell_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        check_mutation(sov_shell_session, x_sov_shell_token)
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

    @app.get("/api/vault/works/{work_id}/export/docx")
    def export_work_docx_route(
        work_id: str, sov_shell_session: str | None = Cookie(default=None)
    ) -> Response:
        check_session(sov_shell_session)
        bundle = run_or_http(lambda: host.vault.get_work_bundle(work_id))
        slug = _SLUG_RE.sub("-", str(bundle["work"].get("title") or work_id)).strip("-") or work_id
        return Response(
            content=build_story_docx(bundle),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{slug}.docx"'},
        )
