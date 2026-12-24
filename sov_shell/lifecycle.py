"""Gated 6-stage Writer's Lifecycle (Infinite Codex 1-4 -> Editorial 5 -> Publishing 6) and Outline Styles."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

STAGES = ("prewriting", "planning", "drafting", "revising", "editing", "publishing")
STAGE_INDEX = {name: idx for idx, name in enumerate(STAGES)}
STAGE_APP = {
    "prewriting": "codex",
    "planning": "codex",
    "drafting": "codex",
    "revising": "codex",
    "editing": "editorial",
    "publishing": "publishing",
}
LEGACY_PHASE_MAP = {
    "concept": "prewriting",
    "bible": "prewriting",
    "draft": "drafting",
    "revise": "revising",
    "polish": "editing",
    "publish": "publishing",
}

OUTLINE_STYLES: dict[str, dict[str, Any]] = {
    "swain_scene_sequel": {
        "name": "Ken's Swain Scene & Sequel",
        "best_for": ("novel", "short_story"),
        "summary": "Acts/Movements -> Chapters -> Scene (Goal, Conflict, Disaster) & Sequel (Emotion, Thought, Decision, Action to New Goal).",
        "starter_beats": [
            (
                "Act I: Setup",
                "Chapter 1",
                "scene",
                "Opening Scene: The Hook",
                "Establish protagonist's immediate goal and disrupt the ordinary world.",
            ),
            (
                "Act I: Setup",
                "Chapter 1",
                "sequel",
                "Sequel 1: The Aftermath",
                "Process the opening shock (Emotion -> Thought -> Decision -> Action to New Goal).",
            ),
            (
                "Act II: Escalation",
                "Chapter 2",
                "scene",
                "Turning Point Scene",
                "Raise stakes as the first plan fails under real opposition.",
            ),
        ],
    },
    "plot_casting": {
        "name": "Plot Casting (Emotional Arc)",
        "best_for": ("novel", "short_story"),
        "summary": "Starts from Universal Truth + Macro Emotional Arc (X -> Y), casting Unsinkable Moments and connective beats.",
        "starter_beats": [
            (
                "Movement I: Start (X)",
                "Anchor 1",
                "scene",
                "Unsinkable Moment: Opening Feeling",
                "Deliver the opening emotional tone unmistakably.",
            ),
            (
                "Movement II: Escalation",
                "Anchor 2",
                "scene",
                "Unsinkable Moment: Peak Friction",
                "Force the character to confront the Universal Truth.",
            ),
            (
                "Movement III: End (Y)",
                "Anchor 3",
                "scene",
                "Unsinkable Moment: Catharsis",
                "Deliver the earned closing emotional transformation.",
            ),
        ],
    },
    "three_act": {
        "name": "Three-Act Structure",
        "best_for": ("novel",),
        "summary": "Classic Setup, Confrontation with Midpoint shift, and Climax/Resolution.",
        "starter_beats": [
            (
                "Act I: Setup",
                "Chapter 1",
                "scene",
                "Inciting Incident",
                "Pull the protagonist out of equilibrium.",
            ),
            (
                "Act II: Confrontation",
                "Chapter 2",
                "scene",
                "Midpoint Reversal",
                "Shift from reactive survival to proactive pursuit.",
            ),
            (
                "Act III: Resolution",
                "Chapter 3",
                "scene",
                "Climax & Aftermath",
                "Resolve the central dramatic question.",
            ),
        ],
    },
    "short_story_5beat": {
        "name": "5-Beat Short Story",
        "best_for": ("short_story",),
        "summary": "Tight five-beat arc built for 1,500-7,500 word short fiction.",
        "starter_beats": [
            (
                "Opening",
                "Beat 1",
                "scene",
                "Hook & Want",
                "Drop into motion with a concrete desire.",
            ),
            (
                "Middle",
                "Beat 2",
                "scene",
                "Complication",
                "First attempt fails and narrows options.",
            ),
            (
                "Climax",
                "Beat 3",
                "scene",
                "Turn & Resolution",
                "Decisive choice with a resonant closing image.",
            ),
        ],
    },
    "seven_point": {
        "name": "Seven-Point Structure (Work Backward from Ending)",
        "best_for": ("novel", "novella", "novelette"),
        "summary": "Dan Wells' method: pin Resolution first, derive opposite Hook, then Midpoint and Pinch Points.",
        "acts": [
            ("Act I: Hook & Plot Turn 1", 20),
            ("Act II-A: Pinch 1 & Midpoint", 30),
            ("Act II-B: Pinch 2 & Plot Turn 2", 30),
            ("Act III: Resolution", 20),
        ],
        "starter_beats": [
            (
                "Act I: Hook & Plot Turn 1",
                "Chapter 1",
                "scene",
                "Opening Hook",
                "Show the starting state opposite your resolution.",
            ),
            (
                "Act I: Hook & Plot Turn 1",
                "Chapter 1",
                "sequel",
                "Plot Turn 1 Aftermath",
                "Process the call to action and commit.",
            ),
            (
                "Act II-A: Pinch 1 & Midpoint",
                "Chapter 2",
                "scene",
                "Midpoint Shift",
                "Move from reactive survival to proactive pursuit.",
            ),
        ],
    },
    "save_the_cat": {
        "name": "Save the Cat! (15 Positioned Beats)",
        "best_for": ("novel", "epic_novel"),
        "summary": "Commercial 15-beat structure with Fun & Games (20%), Midpoint (50%), and All Is Lost (75%).",
        "acts": [
            ("Act I: Setup → Break Into Two", 23),
            ("Act II-A: B-Story, Fun & Games, Midpoint", 30),
            ("Act II-B: Bad Guys Close In → Dark Night", 27),
            ("Act III: Break Into Three → Final Image", 20),
        ],
        "starter_beats": [
            (
                "Act I: Setup → Break Into Two",
                "Chapter 1",
                "scene",
                "Opening Image & Catalyst",
                "Show the before-snapshot and disrupt equilibrium.",
            ),
            (
                "Act II-A: B-Story, Fun & Games, Midpoint",
                "Chapter 2",
                "scene",
                "Promise of the Premise",
                "Deliver the core adventure and midpoint turn.",
            ),
            (
                "Act II-B: Bad Guys Close In → Dark Night",
                "Chapter 3",
                "sequel",
                "All Is Lost / Dark Night",
                "Absorb the lowest blow before the final insight.",
            ),
        ],
    },
    "heros_journey": {
        "name": "The Hero's Journey (12 Stages)",
        "best_for": ("novel", "epic_novel"),
        "summary": "Mythic transformation arc: Departure (23%), Initiation (50%), Return with Elixir (27%).",
        "acts": [
            ("Departure (Ordinary World → Threshold)", 23),
            ("Initiation (Tests, Cave, Ordeal, Reward)", 50),
            ("Return (Road Back, Resurrection, Elixir)", 27),
        ],
        "starter_beats": [
            (
                "Departure (Ordinary World → Threshold)",
                "Chapter 1",
                "scene",
                "Call to Adventure",
                "Pull the hero from the ordinary world.",
            ),
            (
                "Initiation (Tests, Cave, Ordeal, Reward)",
                "Chapter 2",
                "scene",
                "The Ordeal",
                "Confront the central crisis.",
            ),
            (
                "Return (Road Back, Resurrection, Elixir)",
                "Chapter 3",
                "scene",
                "Resurrection & Return",
                "Face the final test transformed.",
            ),
        ],
    },
    "romancing_the_beat": {
        "name": "Romancing the Beat (Gwen Hayes)",
        "best_for": ("novel", "novella"),
        "summary": "Tracks two protagonists through Setup (25%), Falling (25%), Retreating (25%), and Fighting for Love (25%).",
        "acts": [
            ("Phase 1: Setup (Meet, No Way, Adhesion)", 25),
            ("Phase 2: Falling (Deepening, Midpoint)", 25),
            ("Phase 3: Retreating (Retreat, Black Moment)", 25),
            ("Phase 4: Fighting for Love (Grand Gesture, HEA)", 25),
        ],
        "starter_beats": [
            (
                "Phase 1: Setup (Meet, No Way, Adhesion)",
                "Chapter 1",
                "scene",
                "The Meet & Resistance",
                "Spark attraction while showing why love feels impossible.",
            ),
            (
                "Phase 2: Falling (Deepening, Midpoint)",
                "Chapter 2",
                "scene",
                "Midpoint Intimacy",
                "Drop walls and make the bond real.",
            ),
            (
                "Phase 3: Retreating (Retreat, Black Moment)",
                "Chapter 3",
                "sequel",
                "Black Moment",
                "Old wounds fracture trust before the grand gesture.",
            ),
        ],
    },
    "article_feature": {
        "name": "Feature Article Outline",
        "best_for": ("article", "essay"),
        "summary": "Hook/Lede, Thesis/Nut Graf, Evidence, Counterargument, and Takeaways.",
        "starter_beats": [
            (
                "Opening",
                "Lede & Nut Graf",
                "unit",
                "Hook & Core Thesis",
                "State the vivid opening hook and why the reader should care now.",
            ),
            (
                "Body",
                "Evidence & Context",
                "unit",
                "Key Evidence & Sources",
                "Present verified facts, dates, and cited claims.",
            ),
            (
                "Closing",
                "Nuance & Kicker",
                "unit",
                "Counterargument & Takeaway",
                "Address the strongest objection and leave a sharp takeaway.",
            ),
        ],
    },
}


def normalize_stage(raw: str | None) -> str:
    val = str(raw or "prewriting").strip().lower()
    val = LEGACY_PHASE_MAP.get(val, val)
    return val if val in STAGE_INDEX else "prewriting"


def ensure_lifecycle_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add gated lifecycle & drill-down outline columns to an existing vault.sqlite."""
    w_cols = {r[1] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
    for col, ddl in (
        ("unlocked_stage", "TEXT NOT NULL DEFAULT 'prewriting'"),
        ("draft_number", "INTEGER NOT NULL DEFAULT 1"),
        ("outline_style", "TEXT NOT NULL DEFAULT ''"),
        ("emotional_arc_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("genre", "TEXT NOT NULL DEFAULT ''"),
        ("mice_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("pinned_ending", "TEXT NOT NULL DEFAULT ''"),
        ("prose_mode", "TEXT NOT NULL DEFAULT 'human_only'"),
        ("canon_tier", "TEXT NOT NULL DEFAULT 'primary'"),
        ("writing_mode", "TEXT NOT NULL DEFAULT 'plotter'"),
        ("words_per_scene", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in w_cols:
            conn.execute(f"ALTER TABLE works ADD COLUMN {col} {ddl}")
    e_cols = {r[1] for r in conn.execute("PRAGMA table_info(world_entries)").fetchall()}
    for col, ddl in (
        ("canon_tier", "TEXT NOT NULL DEFAULT 'primary'"),
        ("contributed_by", "TEXT NOT NULL DEFAULT ''"),
        ("overrides_entry_id", "TEXT NOT NULL DEFAULT ''"),
        ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ("supersedes_id", "TEXT NOT NULL DEFAULT ''"),
        ("valid_from", "TEXT NOT NULL DEFAULT ''"),
        ("valid_until", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in e_cols:
            conn.execute(f"ALTER TABLE world_entries ADD COLUMN {col} {ddl}")
    s_cols = {r[1] for r in conn.execute("PRAGMA table_info(sections)").fetchall()}
    for col, ddl in (
        ("act_title", "TEXT NOT NULL DEFAULT 'Act I'"),
        ("chapter_title", "TEXT NOT NULL DEFAULT 'Chapter 1'"),
        ("beat_type", "TEXT NOT NULL DEFAULT 'scene'"),
        ("swain_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("include_in_edition", "INTEGER NOT NULL DEFAULT 1"),
    ):
        if col not in s_cols:
            conn.execute(f"ALTER TABLE sections ADD COLUMN {col} {ddl}")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS codex_scene_links ("
        "story_id INTEGER NOT NULL, codex_scene_id INTEGER NOT NULL, "
        "work_id TEXT NOT NULL, section_id TEXT NOT NULL, "
        "PRIMARY KEY (work_id, story_id, codex_scene_id))"
    )
    link_cols = {row[1] for row in conn.execute("PRAGMA table_info(codex_scene_links)")}
    if "prose_base" not in link_cols:
        conn.execute("ALTER TABLE codex_scene_links ADD COLUMN prose_base TEXT")
    # Normalize any legacy phase names safely and ensure seeded Saltmarsh work starts at drafting
    for old_p, new_p in LEGACY_PHASE_MAP.items():
        conn.execute("UPDATE works SET phase=? WHERE phase=?", (new_p, old_p))
    conn.execute(
        "UPDATE works SET unlocked_stage='drafting', outline_style='swain_scene_sequel', "
        "genre=CASE WHEN genre='' THEN 'Gothic Mystery' ELSE genre END "
        "WHERE id='work_saltmarsh' AND unlocked_stage='prewriting'"
    )
    conn.commit()


def recommend_outline_style(doc_type: str, target_words: int = 80000) -> str:
    if doc_type in ("article", "essay"):
        return "article_feature"
    if doc_type == "short_story" or target_words <= 10000:
        return "short_story_5beat"
    return "swain_scene_sequel"


_GENRE_SCENE_WORDS: tuple[tuple[str, int], ...] = (
    ("thriller", 1200),
    ("action", 1200),
    ("suspense", 1300),
    ("naval", 1500),
    ("mystery", 1700),
    ("romance", 1700),
    ("horror", 1500),
    ("weird", 1500),
    ("sci-fi", 2000),
    ("science fiction", 2000),
    ("epic", 2500),
    ("fantasy", 2200),
    ("historical", 1800),
)


def suggest_words_per_scene(doc_type: str, genre: str = "", target_words: int = 80000) -> int:
    if doc_type == "short_story" or target_words <= 7500:
        return 500
    if doc_type in ("article", "essay"):
        return 400
    low = (genre or "").lower()
    for key, words in _GENRE_SCENE_WORDS:
        if key in low:
            return words
    return 1800


def _style_acts(style: dict[str, Any] | None) -> list[tuple[str, int]]:
    if style and style.get("acts"):
        return list(style["acts"])
    if style and style.get("starter_beats"):
        names = list(dict.fromkeys(b[0] for b in style["starter_beats"]))
        if len(names) == 3:
            return [(names[0], 25), (names[1], 50), (names[2], 25)]
        base = 100 // max(1, len(names))
        rem = 100 - base * len(names)
        mid = len(names) // 2
        return [(n, base + (rem if i == mid else 0)) for i, n in enumerate(names)]
    return [("Act I", 25), ("Act II", 50), ("Act III", 25)]


def compute_act_budgets(
    work: dict[str, Any], sections: list[dict[str, Any]], wps: int
) -> list[dict[str, Any]]:
    style = OUTLINE_STYLES.get(str(work.get("outline_style") or "")) or OUTLINE_STYLES.get(
        recommend_outline_style(
            str(work.get("doc_type") or "novel"), int(work.get("target_words") or 80000)
        )
    )
    acts = _style_acts(style)
    target_total = max(500, int(work.get("target_words") or 80000))
    out: list[dict[str, Any]] = []
    for act_name, pct in acts:
        act_secs = [s for s in sections if (s.get("act_title") or "Act I") == act_name]
        tw = int(round(target_total * (pct / 100.0)))
        aw = sum(int(s.get("word_count") or 0) for s in act_secs)
        out.append(
            {
                "act": act_name,
                "percent": pct,
                "target_words": tw,
                "actual_words": aw,
                "est_scenes": max(1, int(round(tw / max(200, wps)))),
                "actual_scenes": len(act_secs),
            }
        )
    return out


def _prewriting_checks(work: dict[str, Any], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if (work.get("writing_mode") or "plotter") == "pantser":
        return [
            {
                "id": "title_format",
                "label": "Title & format set (Pantser fast-start)",
                "ok": bool(
                    (work.get("title") or "").strip() and (work.get("doc_type") or "").strip()
                ),
            }
        ]
    return [
        {
            "id": "format_genre",
            "label": "Format, target length & genre set",
            "ok": bool(
                (work.get("doc_type") or "").strip()
                and int(work.get("target_words") or 0) >= 500
                and (work.get("genre") or "").strip()
            ),
        },
        {
            "id": "plot",
            "label": "Basic plot (premise & logline)",
            "ok": bool((work.get("premise") or "").strip() and (work.get("logline") or "").strip()),
        },
        {
            "id": "truth",
            "label": "Deep meaning / Universal Truth",
            "ok": bool((work.get("universal_truth") or "").strip()),
        },
        {
            "id": "outline_style",
            "label": "Outline style chosen",
            "ok": bool((work.get("outline_style") or "").strip()),
        },
    ]


def _stage_checklist(
    stage: str,
    work: dict[str, Any],
    sections: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    milestones: list[dict[str, Any]],
    diagnostics: list[dict[str, str]],
) -> list[dict[str, Any]]:
    if stage == "prewriting":
        return _prewriting_checks(work, entries)
    if stage == "planning":
        return [
            {
                "id": "style",
                "label": "Outline style chosen",
                "ok": bool((work.get("outline_style") or "").strip()),
            },
            {
                "id": "beats",
                "label": "At least 3 Scene/Sequel beats planned",
                "ok": len(sections) >= 3,
            },
            {
                "id": "goals",
                "label": "Every beat has a clear goal",
                "ok": bool(sections)
                and all(bool((s.get("beat_goal") or "").strip()) for s in sections),
            },
        ]
    if stage == "drafting":
        drafted = [s for s in sections if int(s.get("word_count") or 0) >= 15]
        return [
            {
                "id": "prose",
                "label": "At least 1 scene/section drafted (15+ words)",
                "ok": len(drafted) >= 1,
            },
            {
                "id": "outline_exists",
                "label": "Active scenes linked to outline",
                "ok": len(sections) >= 1,
            },
        ]
    if stage == "revising":
        warnings = [d for d in diagnostics if d.get("severity") == "warning"]
        return [
            {
                "id": "continuity",
                "label": "Zero unresolved continuity/citation warnings",
                "ok": len(warnings) == 0,
            },
            {
                "id": "draft_saved",
                "label": "At least 1 Draft Milestone saved",
                "ok": len(milestones) >= 1,
            },
        ]
    if stage == "editing":
        return [
            {
                "id": "manuscript",
                "label": "Drafted manuscript ready for final polish",
                "ok": any(int(s.get("word_count") or 0) >= 15 for s in sections),
            },
            {
                "id": "final_ms",
                "label": "Final Manuscript milestone saved",
                "ok": any("final" in str(m.get("name", "")).lower() for m in milestones),
            },
        ]
    return [
        {
            "id": "cover",
            "label": "300 DPI Cover bound & rendered",
            "ok": bool((work.get("cover_project_id") or "").strip()),
        },
        {
            "id": "blurb",
            "label": "Back-cover blurb ready",
            "ok": bool((work.get("blurb") or "").strip()),
        },
    ]


def _stage_state_label(idx: int, current_idx: int, unlocked_idx: int) -> str:
    if idx > unlocked_idx:
        return "locked"
    if idx == current_idx:
        return "current"
    return "completed" if idx < unlocked_idx else "unlocked"


def check_phase_unlock(before: dict[str, Any], updates: dict[str, Any]) -> str:
    target = normalize_stage(str(updates["phase"]))
    unlocked = normalize_stage(
        str(updates.get("unlocked_stage") or before.get("unlocked_stage") or before["phase"])
    )
    eff_mode = str(updates.get("writing_mode") or before.get("writing_mode") or "plotter")
    if eff_mode == "pantser" and STAGE_INDEX[unlocked] < STAGE_INDEX["drafting"]:
        unlocked = "drafting"
    if STAGE_INDEX[target] > STAGE_INDEX[unlocked]:
        raise PermissionError(f"stage_locked:{target}")
    return target


def _resolved_unlocked(work: dict[str, Any], current: str) -> tuple[str, str]:
    mode = str(work.get("writing_mode") or "plotter")
    unlocked = normalize_stage(work.get("unlocked_stage") or current)
    if mode == "pantser" and STAGE_INDEX[unlocked] < STAGE_INDEX["drafting"]:
        unlocked = "drafting"
    return mode, (current if STAGE_INDEX[current] > STAGE_INDEX[unlocked] else unlocked)


def _stage_ready(stage: str, work: dict[str, Any], checks: list[dict[str, Any]]) -> bool:
    if stage == "prewriting":
        return bool((work.get("title") or "").strip() and (work.get("doc_type") or "").strip())
    return all(c["ok"] for c in checks)


def compute_lifecycle(
    work: dict[str, Any],
    sections: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    milestones: list[dict[str, Any]],
    diagnostics: list[dict[str, str]],
) -> dict[str, Any]:
    """Compute graphical stepper state, strict forward lock status, and readiness checklist."""
    current = normalize_stage(work.get("phase"))
    writing_mode, unlocked = _resolved_unlocked(work, current)
    unlocked_idx, current_idx = STAGE_INDEX[unlocked], STAGE_INDEX[current]
    rec_wps = suggest_words_per_scene(
        str(work.get("doc_type") or "novel"),
        str(work.get("genre") or ""),
        int(work.get("target_words") or 80000),
    )
    wps = int(work.get("words_per_scene") or 0) or rec_wps

    stages_out: list[dict[str, Any]] = []
    for idx, st in enumerate(STAGES):
        checks = _stage_checklist(st, work, sections, entries, milestones, diagnostics)
        done_cnt = sum(1 for c in checks if c["ok"])
        stages_out.append(
            {
                "id": st,
                "number": idx + 1,
                "app": STAGE_APP[st],
                "state": _stage_state_label(idx, current_idx, unlocked_idx),
                "locked": idx > unlocked_idx,
                "percent": int(round((done_cnt / max(1, len(checks))) * 100)),
                "checks": checks,
                "ready_to_advance": _stage_ready(st, work, checks),
            }
        )

    active_info = stages_out[current_idx]
    next_stage = STAGES[current_idx + 1] if current_idx + 1 < len(STAGES) else None
    can_advance = bool(next_stage and active_info["ready_to_advance"])
    eff_wps = max(200, wps)
    target_w = int(work.get("target_words") or 80000)
    est_scenes = max(1, (target_w + eff_wps // 2) // eff_wps)
    return {
        "current_stage": current,
        "unlocked_stage": unlocked,
        "active_app": STAGE_APP[current],
        "writing_mode": writing_mode,
        "draft_number": int(work.get("draft_number") or 1),
        "outline_style": work.get("outline_style") or "",
        "recommended_style": recommend_outline_style(
            str(work.get("doc_type") or "novel"), target_w
        ),
        "words_per_scene": wps,
        "recommended_words_per_scene": rec_wps,
        "estimated_scenes": est_scenes,
        "act_budgets": compute_act_budgets(work, sections, wps),
        "can_advance": can_advance,
        "next_stage": next_stage,
        "active_checks": active_info["checks"],
        "active_percent": active_info["percent"],
        "stages": stages_out,
        "outline_styles": {
            k: {
                "name": v["name"],
                "summary": v["summary"],
                "best_for": list(v["best_for"]),
                "acts": _style_acts(v),
            }
            for k, v in OUTLINE_STYLES.items()
        },
    }


@contextmanager
def atomic_batch(vault: Any, scope: str, summary: str) -> Iterator[None]:
    """Group multiple vault mutations into one SQLite transaction and one atomic Undo step."""
    with vault._lock:
        if vault._batch_ops is not None:
            yield
            return
        vault._batch_ops = []
        try:
            yield
            ops = vault._batch_ops
            vault._batch_ops = None
            if ops:
                vault._record_undo_ops(scope, summary, ops)
            vault._conn.commit()
        except Exception:
            vault._batch_ops = None
            vault._conn.rollback()
            raise


def _allocate_act_slots(acts: list[tuple[str, int]], total: int) -> list[str]:
    if not acts or total <= 0:
        return []
    raw = [total * (pct / 100.0) for _, pct in acts]
    min_each = 1 if total >= len(acts) else 0
    counts = [max(min_each, int(val)) for val in raw]
    rem = total - sum(counts)
    while rem < 0:
        hi = max(range(len(counts)), key=lambda i: counts[i])
        counts[hi] -= 1
        rem += 1
    order = sorted(range(len(acts)), key=lambda i: (raw[i] - counts[i], acts[i][1]), reverse=True)
    for idx in order[: max(0, rem)]:
        counts[idx] += 1
    out: list[str] = []
    for (act_name, _), cnt in zip(acts, counts, strict=True):
        out.extend([act_name] * cnt)
    return out[:total]


def apply_outline_style_op(
    vault: Any, work_id: str, style_key: str, *, seed_beats: bool = True, target_slots: int = 0
) -> dict[str, Any]:
    if style_key not in OUTLINE_STYLES:
        raise ValueError(f"unknown_outline_style:{style_key}")
    with atomic_batch(vault, f"work:{work_id}", f"Applied outline '{style_key}'"):
        bundle = vault.update_work(work_id, {"outline_style": style_key})
        if target_slots > 0:
            acts = _style_acts(OUTLINE_STYLES[style_key])
            capped = min(max(1, target_slots), 60)
            for idx, act_name in enumerate(_allocate_act_slots(acts, capped)):
                vault.add_section(
                    work_id,
                    title=f"Scene {idx + 1}",
                    beat_goal=f"Planned beat {idx + 1} ({act_name})",
                    act_title=act_name,
                    chapter_title="",
                    beat_type="scene",
                )
        elif seed_beats and not bundle["sections"]:
            for act, _chap, btype, title, goal in OUTLINE_STYLES[style_key]["starter_beats"]:
                vault.add_section(
                    work_id,
                    title=title,
                    beat_goal=goal,
                    act_title=act,
                    chapter_title="",
                    beat_type=btype,
                )
    return vault.get_work_bundle(work_id)


def advance_stage_op(vault: Any, work_id: str) -> dict[str, Any]:
    with vault._lock:
        lc = vault.get_work_bundle(work_id)["lifecycle"]
        if not lc["can_advance"] or not lc["next_stage"]:
            raise ValueError(
                "stage_not_ready:"
                + "; ".join(c["label"] for c in lc["active_checks"] if not c["ok"])
            )
        cur, nxt, dnum, unlocked = (
            lc["current_stage"],
            lc["next_stage"],
            int(lc["draft_number"]),
            lc["unlocked_stage"],
        )
        with atomic_batch(vault, f"work:{work_id}", f"Advanced stage {cur} -> {nxt}"):
            if cur == "drafting" and nxt == "revising":
                vault.save_milestone(
                    work_id,
                    name=f"Draft {dnum} — First Complete Pass",
                    note="Frozen on advance to Revising",
                )
            elif cur == "revising" and nxt == "editing":
                vault.save_milestone(
                    work_id,
                    name=f"Draft {dnum} — Manuscript for Editing",
                    note="Handed off from Infinite Codex to Editorial",
                )
            elif cur == "editing" and nxt == "publishing":
                vault.save_milestone(
                    work_id,
                    name=f"Final Manuscript (Draft {dnum})",
                    note="Frozen on advance to Publishing",
                )
            new_unlocked = nxt if STAGE_INDEX[nxt] > STAGE_INDEX[unlocked] else unlocked
            return vault.update_work(
                work_id, {"phase": nxt, "unlocked_stage": new_unlocked}, allow_lifecycle_fields=True
            )


def start_next_draft_op(
    vault: Any, work_id: str, *, return_to: str = "planning", note: str = ""
) -> dict[str, Any]:
    target = normalize_stage(return_to)
    if target not in ("prewriting", "planning", "drafting"):
        raise ValueError("invalid_draft_return_stage")
    with vault._lock:
        dnum = int(vault.get_work_bundle(work_id)["work"].get("draft_number") or 1)
        nxt_num = dnum + 1
        with atomic_batch(vault, f"work:{work_id}", f"Started Draft {nxt_num}"):
            vault.save_milestone(
                work_id,
                name=f"Draft {dnum} Archive",
                note=note or "Saved before starting next draft cycle",
            )
            return vault.update_work(
                work_id,
                {"draft_number": nxt_num, "active_draft_name": f"Draft {nxt_num}", "phase": target},
                allow_lifecycle_fields=True,
            )
