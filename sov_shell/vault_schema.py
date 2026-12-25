"""Schema, seed data, and deterministic diagnostics for SovereignWorks Unified Vault."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

DOC_TYPES = ("novel", "short_story", "article", "essay")
PHASES = ("concept", "bible", "draft", "revise", "polish", "publish")
TRUTH_MODES = ("real_fact", "fictional_canon")
PAPER_CALIPER = {"cream": 0.0025, "white": 0.002252}
_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS author_profiles (
    id TEXT PRIMARY KEY, pen_name TEXT NOT NULL, bio TEXT NOT NULL DEFAULT '',
    co_authors_json TEXT NOT NULL DEFAULT '[]', is_default INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worlds (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS world_entries (
    id TEXT PRIMARY KEY, world_id TEXT NOT NULL REFERENCES worlds(id) ON DELETE CASCADE,
    truth_mode TEXT NOT NULL, entry_type TEXT NOT NULL, name TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '', timeline_date TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '[]', archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS works (
    id TEXT PRIMARY KEY, doc_type TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'concept',
    title TEXT NOT NULL, subtitle TEXT NOT NULL DEFAULT '', authors_json TEXT NOT NULL DEFAULT '[]',
    world_id TEXT REFERENCES worlds(id) ON DELETE SET NULL, premise TEXT NOT NULL DEFAULT '',
    universal_truth TEXT NOT NULL DEFAULT '', logline TEXT NOT NULL DEFAULT '',
    target_words INTEGER NOT NULL DEFAULT 80000, trim_size TEXT NOT NULL DEFAULT '6x9',
    paper_stock TEXT NOT NULL DEFAULT 'cream', isbn TEXT NOT NULL DEFAULT '',
    blurb TEXT NOT NULL DEFAULT '', series_name TEXT NOT NULL DEFAULT '',
    series_number INTEGER NOT NULL DEFAULT 1, cover_project_id TEXT NOT NULL DEFAULT '',
    active_draft_name TEXT NOT NULL DEFAULT 'First Draft',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sections (
    id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, title TEXT NOT NULL, beat_goal TEXT NOT NULL DEFAULT '',
    pov TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '',
    timeline_date TEXT NOT NULL DEFAULT '', prose TEXT NOT NULL DEFAULT '',
    word_count INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'draft',
    archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS draft_milestones (
    id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', phase TEXT NOT NULL,
    snapshot_json TEXT NOT NULL, word_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scrapbook_items (
    id TEXT PRIMARY KEY, work_id TEXT, world_id TEXT, kind TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vault_undo (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, summary TEXT NOT NULL,
    ops_json TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def count_words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def extract_year(val: str) -> int | None:
    m = _YEAR_RE.search(val or "")
    return int(m.group(1)) if m else None


def estimate_pages_and_spine(word_count: int, paper_stock: str) -> tuple[int, float]:
    pages = max(24, int(math.ceil(max(word_count, 6600) / 275.0)))
    caliper = PAPER_CALIPER.get(paper_stock, 0.0025)
    return pages, round(pages * caliper, 4)


def section_version(sec: dict[str, Any]) -> str:
    raw_sw = sec.get("swain")
    sw = raw_sw if isinstance(raw_sw, dict) else {}
    payload = {
        "updated_at": str(sec.get("updated_at") or ""),
        "title": str(sec.get("title") or ""),
        "prose": str(sec.get("prose") or ""),
        "pov": str(sec.get("pov") or ""),
        "beat_goal": str(sec.get("beat_goal") or ""),
        "act_title": str(sec.get("act_title") or ""),
        "chapter_title": str(sec.get("chapter_title") or ""),
        "location": str(sec.get("location") or ""),
        "timeline_date": str(sec.get("timeline_date") or ""),
        "include_in_edition": bool(sec.get("include_in_edition", 1)),
        "swain": sw,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for k in ("authors_json", "co_authors_json", "sources_json", "mice_json"):
        if k in out:
            out[k[:-5]] = json.loads(out.pop(k) or "[]")
    for k in ("emotional_arc_json", "swain_json"):
        if k in out:
            out[k[:-5]] = json.loads(out.pop(k) or "{}")
    if "prose" in out and "updated_at" in out:
        out["version"] = section_version(out)
    return out


def update_section_checked(
    vault: Any,
    section_id: str,
    patch: dict[str, Any],
    expected_version: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Atomically verify expected_version under vault._lock before updating a section."""
    with vault._lock:
        row = vault._conn.execute("SELECT * FROM sections WHERE id=?", (section_id,)).fetchone()
        if row is None:
            raise KeyError(f"section_not_found:{section_id}")
        cur = decode_row(row)
        assert cur is not None
        if expected_version and cur.get("version") != expected_version:
            return None, cur
        return vault.update_section(section_id, patch), None


def _anachronism_warnings(
    section: dict[str, Any], fact_years: list[tuple[str, int | None]]
) -> list[dict[str, str]]:
    sy = extract_year(section.get("timeline_date", ""))
    if not sy:
        return []
    raw_sw = section.get("swain")
    sw = raw_sw if isinstance(raw_sw, dict) else {}
    seq = "" if sw.get("no_sequel") else str(sw.get("sequel_prose") or "")
    blob = f"{section.get('title', '')} {section.get('prose', '')} {seq}".lower()
    return [
        {
            "severity": "warning",
            "code": "anachronism",
            "message": f"'{section['title']}' ({sy}) mentions '{fname}' ({fy}).",
        }
        for fname, fy in fact_years
        if fy and fy > sy and fname.lower() in blob
    ]


def _parse_day_num(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str) and val.strip().isdigit():
        num = int(val.strip())
        return num if num > 0 else None
    return None


def _section_warnings(
    sections: list[dict[str, Any]], fact_years: list[tuple[str, int | None]]
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    prev_day: tuple[int, str] | None = None
    for s in sections:
        out.extend(_anachronism_warnings(s, fact_years))
        raw_sw = s.get("swain")
        sw: dict[str, Any] = raw_sw if isinstance(raw_sw, dict) else {}
        if s.get("beat_type") == "scene" and sw and not (sw.get("disaster") or "").strip():
            out.append(
                {
                    "severity": "warning",
                    "code": "incomplete_scene_card",
                    "message": f"Scene '{s['title']}' is missing its Swain Disaster field.",
                }
            )
        day_num = _parse_day_num(sw.get("day_number"))
        if day_num is not None:
            if prev_day and day_num < prev_day[0]:
                out.append(
                    {
                        "severity": "warning",
                        "code": "timeline_regression",
                        "message": f"'{s['title']}' (Day {day_num}) comes after '{prev_day[1]}' (Day {prev_day[0]}).",
                    }
                )
            prev_day = (day_num, str(s["title"]))
    return out


def compute_diagnostics(
    work: dict[str, Any], sections: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> list[dict[str, str]]:
    diags: list[dict[str, str]] = []
    if not work.get("logline"):
        diags.append(
            {
                "severity": "info",
                "code": "missing_logline",
                "message": "Add a one-sentence logline to anchor your story.",
            }
        )
    active_entries = [e for e in entries if (e.get("status") or "active") == "active"]
    fact_years = [
        (e["name"], extract_year(e.get("timeline_date", "")))
        for e in active_entries
        if e["truth_mode"] == "real_fact"
    ]
    for e in active_entries:
        if e["entry_type"] == "claim" and not e.get("sources"):
            diags.append(
                {
                    "severity": "warning",
                    "code": "uncited_claim",
                    "message": f"Claim '{e['name']}' has no source link yet.",
                }
            )
    return diags + _section_warnings(sections, fact_years)


def _default_author_config() -> tuple[str, list[str]]:
    pen = (os.environ.get("SOV_SHELL_DEFAULT_PEN_NAME") or "").strip() or "A. Writer"
    raw_co = os.environ.get("SOV_SHELL_DEFAULT_CO_AUTHORS") or ""
    return pen, [c.strip() for c in raw_co.split(",") if c.strip()]


def seed_vault_if_empty(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT COUNT(*) FROM author_profiles").fetchone()[0]:
        return
    ts = now_iso()
    pen_name, co_authors = _default_author_config()
    byline_authors = [pen_name, *co_authors]
    conn.execute(
        "INSERT INTO author_profiles (id, pen_name, bio, co_authors_json, is_default, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
        (
            "default",
            pen_name,
            "Fiction author.",
            json.dumps(co_authors),
            ts,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO worlds (id, name, description, genre, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "world_saltmarsh",
            "Saltmarsh Coast",
            "Fogbound New England coastal towns with deep maritime secrets.",
            "Coastal Gothic",
            ts,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO world_entries (id, world_id, truth_mode, entry_type, name, summary, timeline_date, sources_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ent_mara",
            "world_saltmarsh",
            "fictional_canon",
            "character",
            "Mara Vance",
            "Lighthouse keeper guarding the brass lantern ledger.",
            "1924-10-12",
            "[]",
            ts,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO world_entries (id, world_id, truth_mode, entry_type, name, summary, timeline_date, sources_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ent_gale",
            "world_saltmarsh",
            "real_fact",
            "event",
            "Great Atlantic Gale",
            "Historic autumn storm recorded in maritime logs.",
            "1924-10-10",
            json.dumps(["https://archive.example/gale-1924"]),
            ts,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO works (id, doc_type, phase, title, subtitle, authors_json, world_id, premise, universal_truth, logline, target_words, trim_size, paper_stock, isbn, blurb, series_name, series_number, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "work_saltmarsh",
            "novel",
            "draft",
            "The Lantern at Saltmarsh",
            "A Coastal Gothic Mystery",
            json.dumps(byline_authors),
            "world_saltmarsh",
            "A keeper discovers her late father's fog lantern signals something beneath the tide.",
            "Secrets kept to protect the people we love eventually demand their own tide.",
            "When the Saltmarsh fog lantern lights itself during an October gale, keeper Mara Vance must uncover the bargain her family made a century ago.",
            80000,
            "6x9",
            "cream",
            "978-1-960421-10-4",
            "A lantern on a lonely shoal. A town that remembers nothing before the storm.",
            "Saltmarsh Tales",
            1,
            ts,
            ts,
        ),
    )
    prose1 = "The brass lantern at Saltmarsh Point hissed against the wet October salt air as Mara climbed the forty-two iron steps. Below the headland, harbor bells rang twice for an incoming fog bank that smelled of iron and peat."
    conn.execute(
        "INSERT INTO sections (id, work_id, position, title, beat_goal, pov, location, timeline_date, prose, word_count, status, created_at, updated_at) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)",
        (
            "sec_1",
            "work_saltmarsh",
            "Chapter 1: The Signal in the Fog",
            "Establish Mara's ritual and the unlit lantern glowing on its own.",
            "Mara Vance",
            "Saltmarsh Point",
            "1924-10-12",
            prose1,
            count_words(prose1),
            ts,
            ts,
        ),
    )
    conn.execute(
        "INSERT INTO scrapbook_items (id, work_id, world_id, kind, title, content, source_ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "scrap_1",
            "work_saltmarsh",
            "world_saltmarsh",
            "idea",
            "Alternate opening: Harbor Master's ledger",
            "Open from the Harbor Master discovering two missing shipping manifests from 1898.",
            "Brainstorm note",
            ts,
        ),
    )
    conn.commit()
