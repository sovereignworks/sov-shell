"""End-to-end tests for FilmStudio SOV-APP v0, Pull-Only Bombadil GLB Worker, and Agent Inbox."""

from __future__ import annotations

import http.server
import json
import struct
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sov_shell.filmstudio_worker import (
    build_synthetic_glb,
    check_glb_bytes,
    check_glb_file,
    execute_job,
    poll_once,
)
from sov_shell.web import create_app


def _pack_glb(doc: dict[str, Any], bin_body: bytes = b"") -> bytes:
    jraw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    jchunk = jraw + b" " * ((-len(jraw)) % 4)
    chunks = struct.pack("<II", len(jchunk), 0x4E4F534A) + jchunk
    if bin_body:
        bchunk = bin_body + b"\x00" * ((-len(bin_body)) % 4)
        chunks += struct.pack("<II", len(bchunk), 0x004E4942) + bchunk
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


def test_glb_checker_valid_instanced_nonindexed_and_unreachable() -> None:
    data = build_synthetic_glb(instances=3)
    res = check_glb_bytes(data)
    assert res["valid"] is True
    assert res["total_meshes"] == 1
    assert res["unique_meshes"] == 1
    assert res["placements"] == 3
    assert res["stored_triangles"] == 2
    assert res["drawn_triangles"] == 6
    assert res["non_indexed_primitives"] == 0
    assert res["unreachable_meshes"] == 0

    verts = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [
            {"primitives": [{"attributes": {"POSITION": 0}, "mode": 4}]},
            {"primitives": [{"attributes": {"POSITION": 0}, "mode": 4}]},
        ],
        "buffers": [{"byteLength": len(verts)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(verts)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    res2 = check_glb_bytes(_pack_glb(doc, verts))
    assert res2["total_meshes"] == 2
    assert res2["unique_meshes"] == 1
    assert res2["unreachable_meshes"] == 1
    assert res2["non_indexed_primitives"] == 2
    assert res2["stored_triangles"] == 2
    assert res2["drawn_triangles"] == 1


def test_glb_checker_rejects_malformed_cyclic_oob_and_external_uri(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="truncated_glb_header"):
        check_glb_bytes(b"glTF\x02\x00")
    valid = build_synthetic_glb(instances=1)
    with pytest.raises(ValueError, match="invalid_or_mismatched_glb_header"):
        check_glb_bytes(valid[:-4])

    verts = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    bad_idx = struct.pack("<3H", 0, 1, 9)
    bad_idx_doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "buffers": [{"byteLength": len(verts) + len(bad_idx)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(verts)},
            {"buffer": 0, "byteOffset": len(verts), "byteLength": len(bad_idx)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
    }
    with pytest.raises(ValueError, match="index_out_of_bounds"):
        check_glb_bytes(_pack_glb(bad_idx_doc, verts + bad_idx))

    cyclic_doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"children": [1]}, {"children": [0]}],
        "meshes": [],
    }
    with pytest.raises(ValueError, match="cyclic_scene_graph"):
        check_glb_bytes(_pack_glb(cyclic_doc))

    oob_doc = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 4}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 16}],
    }
    with pytest.raises(ValueError, match="buffer_view_out_of_bounds"):
        check_glb_bytes(_pack_glb(oob_doc, b"\x00" * 4))

    ext_uri_doc = {
        "asset": {"version": "2.0"},
        "images": [{"uri": "https://example.invalid/tex.png"}],
    }
    with pytest.raises(ValueError, match="external_uri_forbidden"):
        check_glb_bytes(_pack_glb(ext_uri_doc))

    outside = tmp_path / "secret.glb"
    outside.write_bytes(valid)
    ws = tmp_path / "workspace"
    ws.mkdir()
    with pytest.raises(PermissionError):
        check_glb_file("../secret.glb", ws)

    out = execute_job({"kind": "shell_exec", "payload": {"cmd": "id"}}, ws)
    assert out["ok"] is False
    assert "disallowed_worker_job_kind" in out["error_text"]


def _boot_shell(tmp_path: Path) -> tuple[TestClient, dict[str, str], str]:
    app = create_app(tmp_path / "shell_data")
    client = TestClient(app, base_url="http://127.0.0.1")
    r = client.get("/")
    assert r.status_code == 200
    headers = {"X-Sov-Shell-Token": app.state.csrf_token}
    return client, headers, app.state.film_worker_token


def test_filmstudio_project_director_idempotency_and_worker_roundtrip(tmp_path: Path) -> None:
    client, hdr, wtok = _boot_shell(tmp_path)
    worlds = client.get("/api/film/projects").json()["worlds"]
    world_id = worlds[0]["id"] if worlds else ""

    pr = client.post(
        "/api/film/projects",
        headers=hdr,
        json={"title": "Harbor Flyover", "world_id": world_id, "logline": "Dawn aerial reel"},
    )
    assert pr.status_code == 200
    pid = pr.json()["project"]["id"]

    # Director offline turn emits structured proposals -> apply add_shot
    dr = client.post(
        f"/api/film/projects/{pid}/director",
        headers=hdr,
        json={"message": "Create an opening harbor flyover shot"},
    )
    assert dr.status_code == 200
    proposals = dr.json()["proposals"]
    assert any(p["kind"] == "add_shot" for p in proposals)
    add_prop = next(p for p in proposals if p["kind"] == "add_shot")
    ap = client.post(
        f"/api/film/projects/{pid}/proposals/apply", headers=hdr, json={"proposal": add_prop}
    )
    assert ap.status_code == 200
    shot_id = ap.json()["shot"]["id"]

    # Idempotent job enqueue + 409 conflict on payload mismatch
    j1 = client.post(
        f"/api/film/projects/{pid}/jobs",
        headers=hdr,
        json={
            "kind": "check_glb_selftest",
            "shot_id": shot_id,
            "idempotency_key": "k-selftest-1",
            "payload": {"instances": 3},
        },
    )
    assert j1.status_code == 200
    job_id = j1.json()["job"]["id"]
    j1_dup = client.post(
        f"/api/film/projects/{pid}/jobs",
        headers=hdr,
        json={
            "kind": "check_glb_selftest",
            "shot_id": shot_id,
            "idempotency_key": "k-selftest-1",
            "payload": {"instances": 3},
        },
    )
    assert j1_dup.status_code == 200
    assert j1_dup.json()["job"]["id"] == job_id
    j1_conflict = client.post(
        f"/api/film/projects/{pid}/jobs",
        headers=hdr,
        json={
            "kind": "check_glb_selftest",
            "shot_id": shot_id,
            "idempotency_key": "k-selftest-1",
            "payload": {"instances": 5},
        },
    )
    assert j1_conflict.status_code == 409

    # Fail-closed worker Bearer auth
    assert client.post("/api/film/worker/claim", json={"worker_id": "bombadil"}).status_code == 401
    assert (
        client.post(
            "/api/film/worker/claim",
            headers={"Authorization": "Bearer wrong-token"},
            json={"worker_id": "bombadil"},
        ).status_code
        == 401
    )

    # Worker claims job, wrong worker cannot complete (403), owning worker executes & uploads preview
    claim = client.post(
        "/api/film/worker/claim",
        headers={"Authorization": f"Bearer {wtok}"},
        json={"worker_id": "bombadil", "kinds": ["check_glb_selftest"]},
    )
    assert claim.status_code == 200
    claimed_job = claim.json()["job"]
    assert claimed_job["id"] == job_id

    wrong = client.post(
        f"/api/film/worker/jobs/{job_id}/complete",
        headers={"Authorization": f"Bearer {wtok}"},
        json={"worker_id": "rogue-worker", "ok": True, "result": {}},
    )
    assert wrong.status_code == 403

    outcome = execute_job(claimed_job, tmp_path)
    assert outcome["ok"] is True
    assert outcome["result"]["drawn_triangles"] == 6
    done = client.post(
        f"/api/film/worker/jobs/{job_id}/complete",
        headers={"Authorization": f"Bearer {wtok}"},
        json={
            "worker_id": "bombadil",
            "ok": outcome["ok"],
            "result": outcome["result"],
            "preview_b64": outcome["preview_b64"],
            "preview_ext": outcome["preview_ext"],
        },
    )
    assert done.status_code == 200
    preview_url = done.json()["job"]["preview_url"]
    assert preview_url.startswith("/api/film/previews/fjob_")
    img = client.get(preview_url)
    assert img.status_code == 200
    assert img.content.startswith(b"\x89PNG\r\n\x1a\n")

    bundle = client.get(f"/api/film/projects/{pid}").json()["bundle"]
    assert bundle["shots"][0]["status"] == "preview_ready"
    assert bundle["shots"][0]["preview_url"] == preview_url


def test_agent_inbox_proxy_unconfigured_and_live_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_AGILE_TOKEN_FILE", raising=False)
    client, hdr, _ = _boot_shell(tmp_path)
    r0 = client.get("/api/inbox/handoffs")
    assert r0.status_code == 200
    assert r0.json()["configured"] is False
    assert r0.json()["handoffs"] == []
    assert (
        client.post(
            "/api/inbox/handoffs",
            headers=hdr,
            json={"recipient": "helm", "topic": "Ping", "body": "Hi"},
        ).status_code
        == 503
    )

    recorded: list[dict[str, Any]] = []
    handoffs: list[dict[str, Any]] = []

    class _StubAgile(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            assert self.path == "/v1/rpc"
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw.decode("utf-8"))
            assert body["schema_version"] == 1
            recorded.append({"auth": self.headers.get("Authorization"), "body": body})
            op, params = body["op"], body["args"]
            if op == "post_handoff":
                item = {"id": "hnd_1", "sender_id": "neon", "status": "open", **params}
                handoffs.append(item)
                resp = {"ok": True, "result": item}
            elif op == "list_handoffs":
                resp = {"ok": True, "result": handoffs}
            elif op == "reply_handoff":
                handoffs[0]["reply_text"] = params["reply_text"]
                handoffs[0]["status"] = params["status"]
                resp = {"ok": True, "result": handoffs[0]}
            else:
                resp = {"ok": False, "error": "unknown"}
            out = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubAgile)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        tok_file = tmp_path / "agile_tok"
        tok_file.write_text("stub-agile-token\n", encoding="utf-8")
        monkeypatch.setenv("SOV_AGILE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("SOV_AGILE_TOKEN_FILE", str(tok_file))

        p = client.post(
            "/api/inbox/handoffs",
            headers=hdr,
            json={
                "recipient": "helm",
                "topic": "FilmStudio caller",
                "body": "Ready for Bombadil test.",
                "ref_id": "filmstudio-glb-check-01",
                "needs_human_approval": True,
            },
        )
        assert p.status_code == 200
        assert p.json()["handoff"]["id"] == "hnd_1"

        g = client.get("/api/inbox/handoffs?status=open")
        assert g.status_code == 200
        assert g.json()["configured"] is True
        assert len(g.json()["handoffs"]) == 1

        rep = client.post(
            "/api/inbox/handoffs/hnd_1/reply",
            headers=hdr,
            json={"reply_text": "Approved and provisioned.", "status": "replied"},
        )
        assert rep.status_code == 200
        assert rep.json()["handoff"]["status"] == "replied"
        assert all(c["auth"] == "Bearer stub-agile-token" for c in recorded)
    finally:
        srv.shutdown()
        srv.server_close()


def test_poll_once_rejects_public_internet_url(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        poll_once("https://evil.example.com", "tok", "bombadil", tmp_path)
