"""Pull-only local GPU/Asset Worker for FilmStudio (100% Python 3.12 stdlib).

Runs on Bombadil (or any local workstation) with ZERO inbound ports open:
polls sov-factory over Tailscale HTTPS with a Bearer token, executes strictly
allowlisted local jobs (starting with glTF 2.0 binary `.glb` validation), and
uploads JSON results plus optional small previews back to FilmStudio.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any

_GLB_MAGIC = b"glTF"
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_COMP_INFO: dict[int, tuple[int, str]] = {
    5120: (1, "b"),
    5121: (1, "B"),
    5122: (2, "h"),
    5123: (2, "H"),
    5125: (4, "I"),
    5126: (4, "f"),
}
_TYPE_COMPS: dict[str, int] = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}


def _iter_glb_chunks(data: bytes) -> list[tuple[int, bytes]]:
    if len(data) < 12:
        raise ValueError("truncated_glb_header")
    magic, version, total_len = struct.unpack_from("<4sII", data, 0)
    if magic != _GLB_MAGIC or version != 2 or total_len != len(data):
        raise ValueError("invalid_or_mismatched_glb_header")
    offset, chunks = 12, []
    while offset < total_len:
        if offset + 8 > total_len:
            raise ValueError("truncated_glb_chunk_header")
        chunk_len, chunk_type = struct.unpack_from("<II", data, offset)
        offset += 8
        if offset + chunk_len > total_len:
            raise ValueError("truncated_glb_chunk_body")
        chunks.append((chunk_type, data[offset : offset + chunk_len]))
        offset += chunk_len
    return chunks


def _parse_glb_chunks(data: bytes) -> tuple[dict[str, Any], bytes]:
    json_obj: dict[str, Any] | None = None
    bin_chunk = b""
    for chunk_type, payload in _iter_glb_chunks(data):
        if chunk_type == _CHUNK_JSON and json_obj is None:
            parsed = json.loads(payload.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("invalid_glb_json_root")
            json_obj = parsed
        elif chunk_type == _CHUNK_BIN and not bin_chunk:
            bin_chunk = payload
    if json_obj is None:
        raise ValueError("missing_glb_json_chunk")
    return json_obj, bin_chunk


def _validate_no_external_uris(doc: dict[str, Any]) -> None:
    for section in ("buffers", "images"):
        for item in doc.get(section) or []:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is not None and not str(uri).startswith("data:"):
                raise ValueError(f"external_uri_forbidden:{section}")


def _validate_buffers_and_views(doc: dict[str, Any], bin_len: int) -> list[dict[str, int]]:
    buf_lens: list[int] = []
    for idx, buf in enumerate(doc.get("buffers") or []):
        blen = int(buf.get("byteLength", -1))
        if blen < 0 or (idx == 0 and blen > bin_len):
            raise ValueError("buffer_out_of_bounds")
        buf_lens.append(blen)
    views: list[dict[str, int]] = []
    for bv in doc.get("bufferViews") or []:
        bidx, boff, blen = (
            int(bv.get("buffer", -1)),
            int(bv.get("byteOffset", 0)),
            int(bv.get("byteLength", -1)),
        )
        if (
            bidx < 0
            or bidx >= len(buf_lens)
            or boff < 0
            or blen < 0
            or boff + blen > buf_lens[bidx]
        ):
            raise ValueError("buffer_view_out_of_bounds")
        views.append({"offset": boff, "length": blen, "stride": int(bv.get("byteStride", 0))})
    return views


def _validate_one_accessor(acc: dict[str, Any], views: list[dict[str, int]]) -> dict[str, Any]:
    comp, atype, count = (
        int(acc.get("componentType", 0)),
        str(acc.get("type", "")),
        int(acc.get("count", -1)),
    )
    if comp not in _COMP_INFO or atype not in _TYPE_COMPS or count < 0:
        raise ValueError("invalid_accessor_definition")
    elem_size = _COMP_INFO[comp][0] * _TYPE_COMPS[atype]
    bv_idx, byte_off = acc.get("bufferView"), int(acc.get("byteOffset", 0))
    if bv_idx is None:
        return {
            "componentType": comp,
            "type": atype,
            "count": count,
            "abs_offset": -1,
            "stride": elem_size,
        }
    bv_i = int(bv_idx)
    if bv_i < 0 or bv_i >= len(views) or byte_off < 0:
        raise ValueError("accessor_buffer_view_out_of_bounds")
    view = views[bv_i]
    stride = view["stride"] or elem_size
    needed = 0 if count == 0 else byte_off + (count - 1) * stride + elem_size
    if needed > view["length"]:
        raise ValueError("accessor_exceeds_buffer_view")
    return {
        "componentType": comp,
        "type": atype,
        "count": count,
        "abs_offset": view["offset"] + byte_off,
        "stride": stride,
    }


def _count_primitive_triangles(mode: int, vertex_count: int) -> int:
    if mode == 4:
        return vertex_count // 3
    if mode in (5, 6):
        return max(0, vertex_count - 2)
    return 0


def _check_index_accessor(
    idx_i: int, pos_count: int, accessors: list[dict[str, Any]], bin_chunk: bytes
) -> int:
    if idx_i < 0 or idx_i >= len(accessors):
        raise ValueError("invalid_indices_accessor")
    acc = accessors[idx_i]
    if acc["type"] != "SCALAR" or acc["componentType"] not in (5121, 5123, 5125):
        raise ValueError("invalid_indices_accessor_type")
    if acc["abs_offset"] >= 0:
        fmt = "<" + _COMP_INFO[acc["componentType"]][1]
        for i in range(acc["count"]):
            val = struct.unpack_from(fmt, bin_chunk, acc["abs_offset"] + i * acc["stride"])[0]
            if val >= pos_count:
                raise ValueError("index_out_of_bounds")
    return int(acc["count"])


def _validate_primitive(
    prim: dict[str, Any], accessors: list[dict[str, Any]], bin_chunk: bytes
) -> tuple[int, int]:
    mode = int(prim.get("mode", 4))
    attrs = prim.get("attributes") or {}
    if "POSITION" not in attrs:
        raise ValueError("primitive_missing_position")
    pos_idx = int(attrs["POSITION"])
    if pos_idx < 0 or pos_idx >= len(accessors):
        raise ValueError("invalid_position_accessor")
    pos_count = int(accessors[pos_idx]["count"])
    if prim.get("indices") is not None:
        vcount = _check_index_accessor(int(prim["indices"]), pos_count, accessors, bin_chunk)
        return _count_primitive_triangles(mode, vcount), 0
    return _count_primitive_triangles(mode, pos_count), 1


def _visit_node(
    node_idx: int,
    nodes: list[dict[str, Any]],
    mesh_count: int,
    stack: set[int],
    placements: dict[int, int],
) -> None:
    if node_idx < 0 or node_idx >= len(nodes):
        raise ValueError("invalid_node_index")
    if node_idx in stack:
        raise ValueError("cyclic_scene_graph")
    stack.add(node_idx)
    node = nodes[node_idx]
    if node.get("mesh") is not None:
        mid = int(node["mesh"])
        if mid < 0 or mid >= mesh_count:
            raise ValueError("invalid_mesh_index")
        placements[mid] = placements.get(mid, 0) + 1
    for child in node.get("children") or []:
        _visit_node(int(child), nodes, mesh_count, stack, placements)
    stack.remove(node_idx)


def _walk_scene_nodes(doc: dict[str, Any], mesh_count: int) -> dict[int, int]:
    nodes = doc.get("nodes") or []
    scenes = doc.get("scenes") or []
    if not scenes:
        return {}
    sc_idx = int(doc.get("scene", 0))
    if sc_idx < 0 or sc_idx >= len(scenes):
        raise ValueError("invalid_default_scene")
    placements: dict[int, int] = {}
    for root in scenes[sc_idx].get("nodes") or []:
        _visit_node(int(root), nodes, mesh_count, set(), placements)
    return placements


def check_glb_bytes(data: bytes) -> dict[str, Any]:
    """Validate a binary glTF 2.0 (.glb) payload and compute deterministic mesh/triangle metrics."""
    doc, bin_chunk = _parse_glb_chunks(data)
    asset = doc.get("asset")
    if not isinstance(asset, dict) or asset.get("version") != "2.0":
        raise ValueError("unsupported_gltf_asset_version")
    _validate_no_external_uris(doc)
    views = _validate_buffers_and_views(doc, len(bin_chunk))
    accessors = [_validate_one_accessor(a, views) for a in (doc.get("accessors") or [])]
    meshes = doc.get("meshes") or []
    mesh_tris: list[int] = []
    non_indexed_prims = 0
    for mesh in meshes:
        tris = 0
        for prim in mesh.get("primitives") or []:
            pt, ni = _validate_primitive(prim, accessors, bin_chunk)
            tris += pt
            non_indexed_prims += ni
        mesh_tris.append(tris)
    placement_map = _walk_scene_nodes(doc, len(meshes))
    drawn = sum(mesh_tris[mid] * count for mid, count in placement_map.items())
    return {
        "valid": True,
        "byte_size": len(data),
        "total_meshes": len(meshes),
        "unique_meshes": len(placement_map),
        "placements": sum(placement_map.values()),
        "stored_triangles": sum(mesh_tris),
        "drawn_triangles": drawn,
        "non_indexed_primitives": non_indexed_prims,
        "unreachable_meshes": len(meshes) - len(placement_map),
    }


def check_glb_file(rel_path: str, workspace: Path) -> dict[str, Any]:
    """Read a workspace-confined .glb file (rejecting traversal/symlinks) and inspect it."""
    root = workspace.resolve()
    cand = root / rel_path
    resolved = cand.resolve()
    if cand.is_symlink() or not resolved.is_relative_to(root) or not resolved.is_file():
        raise PermissionError("GLB path must stay inside the configured worker workspace")
    res = check_glb_bytes(resolved.read_bytes())
    res["asset_ref"] = rel_path
    return res


def build_synthetic_glb(instances: int = 3) -> bytes:
    """Build a valid minimal binary GLB (1 indexed 2-triangle quad instanced N times) for self-tests."""
    verts = struct.pack("<12f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0)
    idxs = struct.pack("<6H", 0, 1, 2, 0, 2, 3)
    bin_body = verts + idxs
    bin_chunk = bin_body + (b"\x00" * ((-len(bin_body)) % 4))
    n_inst = max(1, instances)
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": list(range(n_inst))}],
        "nodes": [{"mesh": 0, "translation": [float(i * 2), 0.0, 0.0]} for i in range(n_inst)],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "buffers": [{"byteLength": len(bin_body)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(verts)},
            {"buffer": 0, "byteOffset": len(verts), "byteLength": len(idxs)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 6, "type": "SCALAR"},
        ],
    }
    json_raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    json_chunk = json_raw + (b" " * ((-len(json_raw)) % 4))
    total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
    return (
        struct.pack("<4sII", _GLB_MAGIC, 2, total_len)
        + struct.pack("<II", len(json_chunk), _CHUNK_JSON)
        + json_chunk
        + struct.pack("<II", len(bin_chunk), _CHUNK_BIN)
        + bin_chunk
    )


def make_tiny_preview_png(width: int = 32, height: int = 18) -> str:
    """Create a tiny valid base64 PNG badge using pure stdlib (zero Pillow dependency)."""
    raw = b"".join(b"\x00" + b"\x1d\x4e\xd8" * width for _ in range(height))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(png).decode("ascii")


def execute_job(job: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Execute one strictly allowlisted local FilmStudio worker job."""
    kind = str(job.get("kind") or "")
    raw_payload = job.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    if kind == "check_glb_selftest":
        raw_inst = payload.get("instances", 3)
        if isinstance(raw_inst, bool) or raw_inst is None:
            raise ValueError("invalid_instances")
        metrics = check_glb_bytes(build_synthetic_glb(instances=int(raw_inst)))
        return {
            "ok": True,
            "result": metrics,
            "preview_b64": make_tiny_preview_png(),
            "preview_ext": ".png",
        }
    if kind == "check_glb":
        rel_path = str(payload.get("asset_ref") or payload.get("path") or "").strip()
        if not rel_path:
            return {"ok": False, "result": {}, "error_text": "missing_asset_ref"}
        metrics = check_glb_file(rel_path, workspace)
        return {
            "ok": True,
            "result": metrics,
            "preview_b64": make_tiny_preview_png(),
            "preview_ext": ".png",
        }
    return {"ok": False, "result": {}, "error_text": f"disallowed_worker_job_kind:{kind}"}


def _api_post(
    base_url: str, path: str, token: str, payload: dict[str, Any], timeout: int = 30
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(base_url.strip())
    host = (parsed.hostname or "").lower()
    if not (
        (parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"))
        or (parsed.scheme == "https" and host.endswith(".ts.net"))
    ):
        raise PermissionError("Worker server URL must target loopback http or tailnet https")
    req = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - validated loopback/ts.net URL
        return json.loads(resp.read().decode("utf-8"))


def poll_once(
    server_url: str, token: str, worker_id: str, workspace: Path
) -> dict[str, Any] | None:
    """Claim at most one queued job from FilmStudio, run it locally, and report completion."""
    claimed = _api_post(
        server_url,
        "/api/film/worker/claim",
        token,
        {"worker_id": worker_id, "kinds": ["check_glb", "check_glb_selftest"]},
    )
    job = claimed.get("job")
    if not job:
        return None
    try:
        outcome = execute_job(job, workspace)
    except (ValueError, TypeError, PermissionError, OSError) as exc:
        outcome = {"ok": False, "result": {}, "error_text": str(exc)}
    return _api_post(
        server_url,
        f"/api/film/worker/jobs/{urllib.parse.quote(str(job['id']), safe='')}/complete",
        token,
        {
            "worker_id": worker_id,
            "ok": bool(outcome.get("ok")),
            "result": outcome.get("result") or {},
            "error_text": str(outcome.get("error_text") or ""),
            "preview_b64": str(outcome.get("preview_b64") or ""),
            "preview_ext": str(outcome.get("preview_ext") or ""),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FilmStudio pull-only local worker (zero inbound ports)"
    )
    parser.add_argument("--server", required=True)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--workspace", default=".", type=Path)
    parser.add_argument("--worker-id", default=os.environ.get("COMPUTERNAME") or "bombadil")
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    token = args.token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("Worker token file is empty")
    while True:
        try:
            res = poll_once(args.server, token, str(args.worker_id), args.workspace)
            if res is not None:
                print(
                    json.dumps(
                        {
                            "completed_job": res.get("job", {}).get("id"),
                            "status": res.get("job", {}).get("status"),
                        }
                    )
                )
        except urllib.error.URLError as exc:
            print(json.dumps({"warning": "poll_failed", "detail": str(exc)}))
        if args.once:
            return 0
        time.sleep(max(0.5, float(args.interval)))


if __name__ == "__main__":
    raise SystemExit(main())
