"""FilmStudio SOV-APP v0: Vault-backed Film Projects, Shots, Pull-Only Worker Jobs & Astra Director."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sov_shell.vault import UnifiedVault
from sov_shell.vault_schema import now_iso

ALLOWED_JOB_KINDS = frozenset({"check_glb", "check_glb_selftest"})
ALLOWED_PREVIEW_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm"})
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
DEFAULT_CLAIM_LEASE_SECONDS = 900.0
_PROPOSAL_RE = re.compile(r"```film-proposals\s*(\[[\s\S]*?\])\s*```", re.IGNORECASE)
_VALID_PROPOSAL_KINDS = frozenset({"add_shot", "queue_job", "post_handoff"})

FILMSTUDIO_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS film_projects (
    id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    logline TEXT NOT NULL DEFAULT '',
    director_model TEXT NOT NULL DEFAULT 'gpt-6.3-astra',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS film_shots (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES film_projects(id) ON DELETE CASCADE,
    order_index INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    duration_s REAL NOT NULL DEFAULT 8.0,
    camera_move TEXT NOT NULL DEFAULT 'flyover',
    location TEXT NOT NULL DEFAULT '',
    asset_ref TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    preview_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS film_jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES film_projects(id) ON DELETE CASCADE,
    shot_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    idempotency_key TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_text TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    preview_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    completed_at TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_film_jobs_idempotency
    ON film_jobs(project_id, idempotency_key)
    WHERE idempotency_key <> '';
"""


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with different job inputs."""


def ensure_filmstudio_schema(conn: sqlite3.Connection) -> None:
    """Create FilmStudio tables inside the Unified Vault SQLite DB if missing."""
    conn.executescript(FILMSTUDIO_SCHEMA_SQL)
    conn.commit()


def _decode_job(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    for src, dst in (("payload_json", "payload"), ("result_json", "result")):
        raw = out.pop(src, "{}")
        try:
            out[dst] = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            out[dst] = {}
    return out


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class FilmStudioStore:
    """Vault-backed store for FilmStudio projects, shots, and pull-only worker jobs."""

    def __init__(self, vault: UnifiedVault, previews_dir: Path) -> None:
        self.vault = vault
        self.previews_dir = Path(previews_dir).resolve()
        self.previews_dir.mkdir(parents=True, exist_ok=True)
        with self.vault._lock:
            ensure_filmstudio_schema(self.vault._conn)

    def list_projects(self) -> list[dict[str, Any]]:
        with self.vault._lock:
            rows = self.vault._conn.execute(
                "SELECT * FROM film_projects ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["shot_count"] = int(
                    self.vault._conn.execute(
                        "SELECT COUNT(*) FROM film_shots WHERE project_id = ?", (item["id"],)
                    ).fetchone()[0]
                )
                item["queued_jobs"] = int(
                    self.vault._conn.execute(
                        "SELECT COUNT(*) FROM film_jobs WHERE project_id = ? AND status IN ('queued', 'running')",
                        (item["id"],),
                    ).fetchone()[0]
                )
                out.append(item)
            return out

    def create_project(
        self,
        *,
        title: str,
        world_id: str = "",
        logline: str = "",
        director_model: str = "gpt-6.3-astra",
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Project title is required")
        pid = f"film_{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        with self.vault._lock:
            self.vault._conn.execute(
                "INSERT INTO film_projects (id, world_id, title, logline, director_model, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
                (
                    pid,
                    world_id.strip(),
                    clean_title,
                    logline.strip(),
                    director_model.strip() or "gpt-6.3-astra",
                    ts,
                    ts,
                ),
            )
            self.vault._conn.commit()
            row = self.vault._conn.execute(
                "SELECT * FROM film_projects WHERE id = ?", (pid,)
            ).fetchone()
            return dict(row)

    def get_project_bundle(self, project_id: str) -> dict[str, Any]:
        with self.vault._lock:
            proj = self.vault._conn.execute(
                "SELECT * FROM film_projects WHERE id = ?", (project_id,)
            ).fetchone()
            if not proj:
                raise KeyError(f"Unknown film project: {project_id}")
            shots = [
                dict(r)
                for r in self.vault._conn.execute(
                    "SELECT * FROM film_shots WHERE project_id = ? ORDER BY order_index ASC, created_at ASC",
                    (project_id,),
                ).fetchall()
            ]
            jobs = [
                _decode_job(r)
                for r in self.vault._conn.execute(
                    "SELECT * FROM film_jobs WHERE project_id = ? ORDER BY created_at DESC LIMIT 40",
                    (project_id,),
                ).fetchall()
            ]
            world_entries: list[dict[str, Any]] = []
            wid = str(proj["world_id"] or "")
            if wid:
                wrows = self.vault._conn.execute(
                    "SELECT id, entry_type, name, summary FROM world_entries "
                    "WHERE world_id = ? AND status = 'active' AND archived = 0 ORDER BY name ASC LIMIT 30",
                    (wid,),
                ).fetchall()
                world_entries = [dict(r) for r in wrows]
            return {
                "project": dict(proj),
                "shots": shots,
                "jobs": jobs,
                "world_entries": world_entries,
            }

    def add_shot(
        self,
        project_id: str,
        *,
        title: str,
        duration_s: float = 8.0,
        camera_move: str = "flyover",
        location: str = "",
        asset_ref: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Shot title is required")
        with self.vault._lock:
            exists = self.vault._conn.execute(
                "SELECT 1 FROM film_projects WHERE id = ?", (project_id,)
            ).fetchone()
            if not exists:
                raise KeyError(f"Unknown film project: {project_id}")
            max_idx = self.vault._conn.execute(
                "SELECT COALESCE(MAX(order_index), -1) FROM film_shots WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
            sid = f"shot_{uuid.uuid4().hex[:10]}"
            ts = now_iso()
            self.vault._conn.execute(
                "INSERT INTO film_shots (id, project_id, order_index, title, duration_s, camera_move, "
                "location, asset_ref, notes, status, preview_url, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', '', ?, ?)",
                (
                    sid,
                    project_id,
                    int(max_idx) + 1,
                    clean_title,
                    max(0.5, float(duration_s)),
                    camera_move.strip() or "flyover",
                    location.strip(),
                    asset_ref.strip(),
                    notes.strip(),
                    ts,
                    ts,
                ),
            )
            self.vault._conn.execute(
                "UPDATE film_projects SET updated_at = ? WHERE id = ?", (ts, project_id)
            )
            self.vault._conn.commit()
            return dict(
                self.vault._conn.execute("SELECT * FROM film_shots WHERE id = ?", (sid,)).fetchone()
            )

    def update_shot(self, shot_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {"title", "duration_s", "camera_move", "location", "asset_ref", "notes", "status"}
        clean = {k: v for k, v in patch.items() if k in allowed and v is not None}
        if not clean:
            raise ValueError("No valid shot fields supplied")
        with self.vault._lock:
            row = self.vault._conn.execute(
                "SELECT * FROM film_shots WHERE id = ?", (shot_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown shot: {shot_id}")
            if "asset_ref" in clean and clean["asset_ref"] != row["asset_ref"]:
                clean["preview_url"] = ""
                if clean.get("status") in (None, "checked", "preview_ready"):
                    clean["status"] = "draft"
            ts = now_iso()
            cols = ", ".join(f"{k} = ?" for k in clean)
            vals = [*clean.values(), ts, shot_id]
            self.vault._conn.execute(
                f"UPDATE film_shots SET {cols}, updated_at = ? WHERE id = ?", vals
            )
            self.vault._conn.execute(
                "UPDATE film_projects SET updated_at = ? WHERE id = ?", (ts, row["project_id"])
            )
            self.vault._conn.commit()
            return dict(
                self.vault._conn.execute(
                    "SELECT * FROM film_shots WHERE id = ?", (shot_id,)
                ).fetchone()
            )

    def enqueue_job(
        self,
        project_id: str,
        *,
        kind: str,
        payload: dict[str, Any],
        shot_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        clean_kind = kind.strip()
        if clean_kind not in ALLOWED_JOB_KINDS:
            raise ValueError(f"Unsupported job kind: {clean_kind}")
        idem, clean_shot = idempotency_key.strip(), shot_id.strip()
        with self.vault._lock:
            if not self.vault._conn.execute(
                "SELECT 1 FROM film_projects WHERE id = ?", (project_id,)
            ).fetchone():
                raise KeyError(f"Unknown film project: {project_id}")
            shot_row = None
            if clean_shot:
                shot_row = self.vault._conn.execute(
                    "SELECT asset_ref FROM film_shots WHERE id = ? AND project_id = ?",
                    (clean_shot, project_id),
                ).fetchone()
                if not shot_row:
                    raise ValueError("shot_not_in_project")
            stored_payload = dict(payload)
            if shot_row is not None and "_shot_asset_ref" not in stored_payload:
                stored_payload["_shot_asset_ref"] = shot_row["asset_ref"]
            canon = _canonical_json(stored_payload)
            if idem:
                prev = self.vault._conn.execute(
                    "SELECT * FROM film_jobs WHERE project_id = ? AND idempotency_key = ?",
                    (project_id, idem),
                ).fetchone()
                if prev:
                    try:
                        prev_obj = json.loads(prev["payload_json"])
                        prev_clean = {k: v for k, v in prev_obj.items() if k != "_shot_asset_ref"} if isinstance(prev_obj, dict) else prev_obj
                    except ValueError:
                        prev_clean = prev["payload_json"]
                    cur_clean = {k: v for k, v in payload.items() if k != "_shot_asset_ref"}
                    if (
                        prev["kind"] != clean_kind
                        or prev["shot_id"] != clean_shot
                        or _canonical_json(prev_clean) != _canonical_json(cur_clean)
                    ):
                        raise IdempotencyConflictError(
                            "Idempotency key reused with different payload"
                        )
                    return _decode_job(prev)
            jid = f"fjob_{uuid.uuid4().hex[:10]}"
            ts = now_iso()
            self.vault._conn.execute(
                "INSERT INTO film_jobs (id, project_id, shot_id, kind, status, idempotency_key, "
                "payload_json, created_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
                (jid, project_id, clean_shot, clean_kind, idem, canon, ts),
            )
            if clean_shot:
                self.vault._conn.execute(
                    "UPDATE film_shots SET status = 'queued', updated_at = ? WHERE id = ? AND project_id = ?",
                    (ts, clean_shot, project_id),
                )
            self.vault._conn.commit()
            row = self.vault._conn.execute(
                "SELECT * FROM film_jobs WHERE id = ?", (jid,)
            ).fetchone()
            return _decode_job(row)

    def claim_next_job(
        self,
        worker_id: str,
        kinds: list[str] | None = None,
        *,
        lease_seconds: float = DEFAULT_CLAIM_LEASE_SECONDS,
    ) -> dict[str, Any] | None:
        wid = worker_id.strip()
        if not wid:
            raise ValueError("worker_id is required")
        allowed = [k for k in (kinds or sorted(ALLOWED_JOB_KINDS)) if k in ALLOWED_JOB_KINDS]
        if not allowed:
            return None
        placeholders = ", ".join("?" for _ in allowed)
        with self.vault._lock:
            row = self.vault._conn.execute(
                f"SELECT * FROM film_jobs WHERE kind IN ({placeholders}) "
                "AND (status = 'queued' OR (status = 'running' AND started_at != '' AND started_at <= ?)) "
                "ORDER BY CASE WHEN status = 'queued' THEN 0 ELSE 1 END, created_at ASC LIMIT 1",
                [
                    *allowed,
                    (
                        datetime.now(UTC) - timedelta(seconds=max(0.0, float(lease_seconds)))
                    ).isoformat(),
                ],
            ).fetchone()
            if not row:
                return None
            self.vault._conn.execute(
                "UPDATE film_jobs SET status = 'running', worker_id = ?, started_at = ? WHERE id = ?",
                (wid, now_iso(), row["id"]),
            )
            self.vault._conn.commit()
            return _decode_job(
                self.vault._conn.execute(
                    "SELECT * FROM film_jobs WHERE id = ?", (row["id"],)
                ).fetchone()
            )

    def _save_preview(self, job_id: str, preview_b64: str, preview_ext: str) -> str:
        ext = preview_ext.strip().lower()
        if ext and not ext.startswith("."):
            ext = f".{ext}"
        if ext not in ALLOWED_PREVIEW_EXTS:
            raise ValueError(f"Unsupported preview extension: {preview_ext}")
        raw = base64.b64decode(preview_b64.encode("ascii"), validate=True)
        if not raw or len(raw) > MAX_PREVIEW_BYTES:
            raise ValueError("Preview payload empty or exceeds 4 MiB limit")
        filename = f"{job_id}{ext}"
        target = (self.previews_dir / filename).resolve()
        if not target.is_relative_to(self.previews_dir):
            raise ValueError("Invalid preview path")
        target.write_bytes(raw)
        return f"/api/film/previews/{filename}"

    def complete_job(
        self,
        job_id: str,
        *,
        worker_id: str,
        ok: bool,
        result: dict[str, Any],
        error_text: str = "",
        preview_b64: str = "",
        preview_ext: str = "",
    ) -> dict[str, Any]:
        with self.vault._lock:
            row = self.vault._conn.execute(
                "SELECT rowid, * FROM film_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown film job: {job_id}")
            if row["status"] != "running":
                raise ValueError(f"Job {job_id} is not running (status={row['status']})")
            if row["worker_id"] != worker_id.strip():
                raise PermissionError("Job is claimed by a different worker")
            preview_url = ""
            if ok and preview_b64:
                preview_url = self._save_preview(job_id, preview_b64, preview_ext or ".png")
            ts = now_iso()
            status = "done" if ok else "failed"
            self.vault._conn.execute(
                "UPDATE film_jobs SET status = ?, result_json = ?, error_text = ?, "
                "preview_url = ?, completed_at = ? WHERE id = ?",
                (status, _canonical_json(result), error_text.strip(), preview_url, ts, job_id),
            )
            try:
                job_payload = json.loads(row["payload_json"] or "{}")
            except ValueError:
                job_payload = {}
            cur_shot = (
                self.vault._conn.execute(
                    "SELECT asset_ref FROM film_shots WHERE id = ? AND project_id = ?",
                    (row["shot_id"], row["project_id"]),
                ).fetchone()
                if row["shot_id"]
                else None
            )
            asset_matches = (
                cur_shot is not None
                and (
                    not isinstance(job_payload, dict)
                    or "_shot_asset_ref" not in job_payload
                    or cur_shot["asset_ref"] == job_payload["_shot_asset_ref"]
                )
            )
            if (
                row["shot_id"]
                and asset_matches
                and not self.vault._conn.execute(
                    "SELECT 1 FROM film_jobs WHERE project_id = ? AND shot_id = ? AND (created_at > ? OR (created_at = ? AND rowid > ?)) LIMIT 1",
                    (
                        row["project_id"],
                        row["shot_id"],
                        row["created_at"],
                        row["created_at"],
                        row["rowid"],
                    ),
                ).fetchone()
            ):
                shot_status = (
                    "preview_ready" if (ok and preview_url) else ("checked" if ok else "failed")
                )
                self.vault._conn.execute(
                    "UPDATE film_shots SET status = ?, preview_url = COALESCE(NULLIF(?, ''), preview_url), "
                    "updated_at = ? WHERE id = ? AND project_id = ?",
                    (shot_status, preview_url, ts, row["shot_id"], row["project_id"]),
                )
            self.vault._conn.commit()
            updated = self.vault._conn.execute(
                "SELECT * FROM film_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return _decode_job(updated)


def build_director_prompt(bundle: dict[str, Any], user_prompt: str) -> str:
    """Build a focused Creative Director prompt with project shots, world canon, and proposal schema."""
    proj = bundle["project"]
    shots_txt = (
        "\n".join(
            f"- [{s['id']}] {s['title']} ({s['duration_s']}s, {s['camera_move']}, loc={s['location'] or 'n/a'}, status={s['status']})"
            for s in bundle.get("shots", [])[:20]
        )
        or "(no shots yet)"
    )
    world_txt = (
        "\n".join(
            f"- {e['name']} ({e['entry_type']}): {str(e['summary'] or '')[:140]}"
            for e in bundle.get("world_entries", [])[:12]
        )
        or "(no linked world entries)"
    )
    return (
        "You are the FilmStudio Creative Director inside SovereignWorks.\n"
        "Give concise, practical visual/shot direction. Never include private family assets in specs.\n"
        f"Project: {proj['title']} | Logline: {proj.get('logline') or 'n/a'}\n"
        f"Linked World Canon:\n{world_txt}\n"
        f"Current Shot List:\n{shots_txt}\n\n"
        "When proposing concrete actions, append ONE fenced JSON array block labeled ```film-proposals\n"
        "Allowed objects:\n"
        '  {"kind":"add_shot","title":"...","duration_s":8,"camera_move":"flyover","location":"...","notes":"..."}\n'
        '  {"kind":"queue_job","job_kind":"check_glb_selftest","shot_id":"","payload":{}}\n'
        '  {"kind":"post_handoff","recipient":"neon","topic":"...","body":"...","ref_id":"..."}\n'
        "```\n\n"
        f"Director Request: {user_prompt.strip()}"
    )


def parse_film_proposals(raw_reply: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip ```film-proposals block and return (display_reply, validated_proposals)."""
    match = _PROPOSAL_RE.search(raw_reply or "")
    if not match:
        return (raw_reply or "").strip(), []
    display = (_PROPOSAL_RE.sub("", raw_reply) or "").strip()
    try:
        items = json.loads(match.group(1))
    except json.JSONDecodeError:
        return display, []
    if not isinstance(items, list):
        return display, []
    out = [
        item
        for item in items
        if isinstance(item, dict) and item.get("kind") in _VALID_PROPOSAL_KINDS
    ]
    return display, out[:10]
