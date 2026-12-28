"""Regression tests for the 2026-12-27 weekly-exam FilmStudio findings."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from sov_shell.filmstudio import FilmStudioStore
from sov_shell.filmstudio_worker import execute_job, poll_once
from sov_shell.vault import UnifiedVault


def test_render_preview_rejected_by_allowlist(tmp_path: Path) -> None:
    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="Allowlist")
    with pytest.raises(ValueError, match="Unsupported job kind"):
        store.enqueue_job(proj["id"], kind="render_preview", payload={})


def test_malformed_selftest_payload_reported_without_crash(tmp_path: Path) -> None:
    for bad in (None, True, "nope", []):
        with pytest.raises((ValueError, TypeError)):
            execute_job({"kind": "check_glb_selftest", "payload": {"instances": bad}}, tmp_path)

    posted: list[tuple[str, dict]] = []

    def fake_post(_url: str, path: str, _tok: str, body: dict):
        posted.append((path, body))
        if path.endswith("/claim"):
            return {
                "job": {
                    "id": "fjob_bad",
                    "kind": "check_glb_selftest",
                    "payload": {"instances": None},
                }
            }
        return {"ok": True}

    with patch("sov_shell.filmstudio_worker._api_post", side_effect=fake_post):
        poll_once("http://127.0.0.1:9", "tok", "w1", tmp_path)

    assert len(posted) == 2
    assert posted[1][0].endswith("/fjob_bad/complete")
    assert posted[1][1]["ok"] is False


def test_older_job_completion_does_not_overwrite_newer_shot_state(tmp_path: Path) -> None:
    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="Ordering")
    shot = store.add_shot(proj["id"], title="Harbor")

    job_a = store.enqueue_job(proj["id"], shot_id=shot["id"], kind="check_glb_selftest", payload={})
    job_b = store.enqueue_job(proj["id"], shot_id=shot["id"], kind="check_glb_selftest", payload={})

    store.claim_next_job("w-a")
    store.claim_next_job("w-b")

    store.complete_job(job_b["id"], worker_id="w-b", ok=True, result={"ok": True})
    assert store.get_project_bundle(proj["id"])["shots"][0]["status"] == "checked"

    store.complete_job(job_a["id"], worker_id="w-a", ok=False, result={}, error_text="late fail")
    assert store.get_project_bundle(proj["id"])["shots"][0]["status"] == "checked"


def test_replacing_shot_asset_clears_checked_status_and_preview(tmp_path: Path) -> None:
    import base64

    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="AssetReplace")
    shot = store.add_shot(proj["id"], title="QA", asset_ref="A.glb")

    # Complete a preview job for A.glb so both preview_url and status are populated.
    job_a = store.enqueue_job(proj["id"], shot_id=shot["id"], kind="check_glb_selftest", payload={})
    store.claim_next_job("w-a")
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    store.complete_job(
        job_a["id"],
        worker_id="w-a",
        ok=True,
        result={"ok": True},
        preview_b64=png,
        preview_ext=".png",
    )
    pre = store.get_project_bundle(proj["id"])["shots"][0]
    assert pre["asset_ref"] == "A.glb"
    assert pre["status"] == "preview_ready"
    assert pre["preview_url"] != ""

    # Replacing asset_ref must reset status to draft AND clear stale preview_url.
    replaced = store.update_shot(shot["id"], {"asset_ref": "B.glb"})
    assert replaced["asset_ref"] == "B.glb"
    assert replaced["status"] == "draft"
    assert replaced["preview_url"] == ""

    # An in-flight job enqueued for A.glb before replacement must NOT validate or restore preview on B.glb.
    store.update_shot(shot["id"], {"asset_ref": "A.glb"})
    stale_job = store.enqueue_job(
        proj["id"], shot_id=shot["id"], kind="check_glb_selftest", payload={}
    )
    store.claim_next_job("w-stale")
    store.update_shot(shot["id"], {"asset_ref": "B.glb"})
    store.complete_job(
        stale_job["id"],
        worker_id="w-stale",
        ok=True,
        result={"ok": True},
        preview_b64=png,
        preview_ext=".png",
    )
    after = store.get_project_bundle(proj["id"])["shots"][0]
    assert after["asset_ref"] == "B.glb"
    assert after["status"] == "draft"
    assert after["preview_url"] == ""


def test_legacy_job_missing_asset_snapshot_does_not_promote_shot(tmp_path: Path) -> None:
    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="LegacyShotJob")
    shot = store.add_shot(proj["id"], title="Legacy", asset_ref="B.glb")

    legacy_job = store.enqueue_job(
        proj["id"], shot_id=shot["id"], kind="check_glb_selftest", payload={}
    )
    # Simulate a pre-upgrade row whose payload_json has no _shot_asset_ref snapshot.
    with vault._lock:
        vault._conn.execute(
            "UPDATE film_jobs SET payload_json = '{}' WHERE id = ?", (legacy_job["id"],)
        )
        vault._conn.commit()

    store.claim_next_job("w-legacy")
    done_job = store.complete_job(
        legacy_job["id"], worker_id="w-legacy", ok=True, result={"ok": True}
    )
    assert done_job["status"] == "done"

    after = store.get_project_bundle(proj["id"])["shots"][0]
    assert after["asset_ref"] == "B.glb"
    assert after["status"] == "queued"
    assert after["preview_url"] == ""


def test_caller_supplied_future_asset_ref_cannot_bypass_snapshot(tmp_path: Path) -> None:
    import base64

    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="SpoofedRef")
    shot = store.add_shot(proj["id"], title="Spoof", asset_ref="A.glb")

    # Caller tries to pre-authorise future asset B.glb while shot is still A.glb.
    spoof_job = store.enqueue_job(
        proj["id"],
        shot_id=shot["id"],
        kind="check_glb_selftest",
        payload={"_shot_asset_ref": "B.glb"},
        idempotency_key="spoof-1",
    )

    # Idempotent replay preserves the original job and snapshot.
    replay = store.enqueue_job(
        proj["id"],
        shot_id=shot["id"],
        kind="check_glb_selftest",
        payload={"_shot_asset_ref": "B.glb"},
        idempotency_key="spoof-1",
    )
    assert replay["id"] == spoof_job["id"]

    store.claim_next_job("w-spoof")
    store.update_shot(shot["id"], {"asset_ref": "B.glb"})
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    done = store.complete_job(
        spoof_job["id"],
        worker_id="w-spoof",
        ok=True,
        result={"ok": True},
        preview_b64=png,
        preview_ext=".png",
    )
    assert done["status"] == "done"

    after = store.get_project_bundle(proj["id"])["shots"][0]
    assert after["asset_ref"] == "B.glb"
    assert after["status"] == "draft"
    assert after["preview_url"] == ""
    assert spoof_job["payload"]["_shot_asset_ref"] == "A.glb"
