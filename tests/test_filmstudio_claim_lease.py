"""Regression test for reclaiming expired FilmStudio worker job claims."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sov_shell.filmstudio import FilmStudioStore
from sov_shell.vault import UnifiedVault


def test_claim_next_job_reclaims_expired_running_claim(tmp_path: Path) -> None:
    vault = UnifiedVault(tmp_path / "vault.sqlite")
    store = FilmStudioStore(vault, tmp_path / "previews")
    proj = store.create_project(title="Lease Recovery")
    job = store.enqueue_job(
        proj["id"], kind="check_glb_selftest", payload={}, idempotency_key="lease-1"
    )
    first = store.claim_next_job("worker-a", lease_seconds=60.0)
    assert first and first["id"] == job["id"] and first["worker_id"] == "worker-a"

    # Fresh claim must NOT be stolen before lease expiry.
    assert store.claim_next_job("worker-b", lease_seconds=60.0) is None

    # Simulate crashed worker whose started_at is older than the claim lease.
    stale_ts = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    vault._conn.execute("UPDATE film_jobs SET started_at = ? WHERE id = ?", (stale_ts, job["id"]))
    vault._conn.commit()

    reclaimed = store.claim_next_job("worker-b", lease_seconds=60.0)
    assert reclaimed and reclaimed["id"] == job["id"] and reclaimed["worker_id"] == "worker-b"

    # Late completion from the original dead worker is rejected.
    with pytest.raises(PermissionError):
        store.complete_job(job["id"], worker_id="worker-a", ok=True, result={})

    # Reclaiming worker completes cleanly.
    done = store.complete_job(job["id"], worker_id="worker-b", ok=True, result={"ok": True})
    assert done["status"] == "done"
    assert (
        store.enqueue_job(
            proj["id"], kind="check_glb_selftest", payload={}, idempotency_key="lease-1"
        )["status"]
        == "done"
    )
