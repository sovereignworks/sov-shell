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
    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="AssetReplace")
    shot = store.add_shot(proj["id"], title="QA", asset_ref="A.glb")

    checked = store.update_shot(shot["id"], {"status": "checked"})
    assert checked["asset_ref"] == "A.glb"
    assert checked["status"] == "checked"

    replaced = store.update_shot(shot["id"], {"asset_ref": "B.glb"})
    assert replaced["asset_ref"] == "B.glb"
    assert replaced["status"] != "checked", f"B.glb retained stale checked status: {replaced['status']}"
