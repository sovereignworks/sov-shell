"""Trusted visual release-gate caller for sov-shell UI consumers.

Loads required_controls and reference PNG pins from the approved reference manifest
(kept beside the approved reference, never supplied by the screen builder), calls
sov_workflow.beta_tester.run_beta_evaluation with separate desktop/phone vision calls,
and returns a 39f04b9a-compatible receipt that holds downstream release progression on
missing/empty controls, tampered pins, failed controls, missing images, or bad verdicts.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "approved_controls.json"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hold_receipt(scope: dict[str, Any], reasons: list[str], *, manifest_sha256: str = "", view_call_ids: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "schema": "sov-shell.visual-release-receipt/1",
        "ok": False,
        "release_eligible": False,
        "matched": False,
        "journeys_passed": False,
        "images_received": False,
        "verdict": "BLOCK_RELEASE",
        "reviewer_family": "",
        "scope": scope,
        "hold_reasons": reasons,
        "controls_manifest_sha256": manifest_sha256,
        "view_call_ids": dict(view_call_ids or {}),
    }


def _parse_required_controls(raw: Any) -> tuple[list[dict[str, str]] | None, str | None]:
    if not isinstance(raw, list) or not raw:
        return None, "no_required_controls_list"
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None, "invalid_required_control_entry"
        name = str(item.get("name") or "").strip()
        selector = str(item.get("selector") or "").strip()
        if not name or not selector:
            return None, "invalid_required_control_entry"
        cleaned.append({"name": name, "selector": selector})
    return cleaned, None


def _resolve_reference_pins(ref_root: Path, refs: dict[str, Any]) -> tuple[dict[str, Path] | None, dict[str, str], str | None]:
    resolved: dict[str, Path] = {}
    pins: dict[str, str] = {}
    for view in ("desktop", "phone"):
        entry = refs.get(view)
        if not isinstance(entry, dict):
            return None, {}, f"missing_reference_pin:{view}"
        fname = str(entry.get("file") or "").strip()
        pin = str(entry.get("sha256") or "").strip().lower()
        if not fname or "/" in fname or "\\" in fname or not pin:
            return None, {}, f"invalid_reference_pin:{view}"
        rp = ref_root / fname
        if rp.is_symlink() or not rp.is_file():
            return None, {}, f"missing_reference_file:{view}"
        if _sha256_bytes(rp.read_bytes()) != pin:
            return None, {}, f"reference_sha256_mismatch:{view}"
        resolved[view] = rp
        pins[view] = pin
    return resolved, pins, None


def load_approved_reference_manifest(
    reference_dir: Path,
    *,
    expected_manifest_sha256: str,
    builder_workspace: Path | None = None,
) -> tuple[dict[str, Any] | None, str, list[str]]:
    """Load and verify approved_controls.json kept beside the approved reference images."""
    ref_root = Path(reference_dir)
    if builder_workspace is not None and ref_root.resolve().is_relative_to(Path(builder_workspace).resolve()):
        return None, "", ["reference_manifest_inside_builder_workspace"]
    manifest_path = ref_root / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None, "", ["no_required_controls_list:manifest_missing"]
    raw = manifest_path.read_bytes()
    actual_sha = _sha256_bytes(raw)
    if not expected_manifest_sha256 or actual_sha != expected_manifest_sha256.strip().lower():
        return None, actual_sha, ["reference_manifest_sha256_mismatch"]
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None, actual_sha, ["invalid_reference_manifest_json"]
    if not isinstance(doc, dict):
        return None, actual_sha, ["invalid_reference_manifest_shape"]
    cleaned, ctrl_err = _parse_required_controls(doc.get("required_controls"))
    if ctrl_err or cleaned is None:
        return None, actual_sha, [ctrl_err or "no_required_controls_list"]
    resolved_refs, pins, ref_err = _resolve_reference_pins(ref_root, doc.get("references") or {})
    if ref_err or resolved_refs is None:
        return None, actual_sha, [ref_err or "missing_reference_pin"]
    return {
        "page": str(doc.get("page") or "").strip(),
        "required_controls": cleaned,
        "references": resolved_refs,
        "reference_pins": pins,
    }, actual_sha, []


def _verify_control_coverage(
    telemetry: dict[str, Any],
    required_controls: list[dict[str, str]],
) -> list[str]:
    """Independently verify every required control passed in both desktop and phone views."""
    required_names = [c["name"] for c in required_controls]
    journeys = telemetry.get("journeys") or []
    seen_views: dict[str, dict[str, dict[str, Any]]] = {}
    for j in journeys:
        if not isinstance(j, dict):
            continue
        vp = str(j.get("viewport") or "").strip().lower()
        if "390" in vp or "phone" in str(j.get("name") or "").lower():
            view = "phone"
        elif "1440" in vp or "desktop" in str(j.get("name") or "").lower():
            view = "desktop"
        else:
            continue
        checks = {
            str(cc.get("name") or ""): cc
            for cc in (j.get("control_checks") or [])
            if isinstance(cc, dict)
        }
        seen_views[view] = checks
    reasons: list[str] = []
    for view in ("desktop", "phone"):
        if view not in seen_views:
            reasons.append(f"missing_view_controls:{view}")
            continue
        checks = seen_views[view]
        for cname in required_names:
            cc = checks.get(cname)
            if cc is None:
                reasons.append(f"control_missing_check:{view}:{cname}")
            elif cc.get("ok") is not True:
                reasons.append(f"control_failed:{view}:{cname}:{cc.get('reason') or 'failed'}")
    return reasons


def run_visual_release_gate(
    *,
    program_code: str,
    repo_slug: str,
    page_name: str,
    target_sha: str,
    uat_url: str,
    reference_dir: Path,
    expected_manifest_sha256: str,
    persona_spec: dict[str, Any],
    builder_family: str,
    agent_url: str,
    agent_token: str,
    out_dir: Path,
    select_family: str = "local",
    select_model: str = "qwen4-35b-a3b",
    select_review_tier: str = "standard",
    uat_auth_file: Path | None = None,
    builder_workspace: Path | None = None,
    beta_eval_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute the trusted visual gate and return a 39f04b9a-compatible receipt."""
    scope: dict[str, Any] = {
        "page": str(page_name),
        "target_sha": str(target_sha),
        "reference": str(expected_manifest_sha256).strip().lower(),
        "desktop": "",
        "phone": "",
        "builder_family": str(builder_family).strip().lower(),
    }
    manifest, manifest_sha, m_errs = load_approved_reference_manifest(
        reference_dir,
        expected_manifest_sha256=expected_manifest_sha256,
        builder_workspace=builder_workspace,
    )
    if m_errs or manifest is None:
        return _hold_receipt(scope, m_errs or ["no_required_controls_list"], manifest_sha256=manifest_sha)

    if manifest["page"] and manifest["page"] != page_name:
        return _hold_receipt(scope, ["reference_manifest_page_mismatch"], manifest_sha256=manifest_sha)

    # Trusted controls come EXCLUSIVELY from the approved reference manifest, never from builder spec.
    # Pin capture viewport dimensions to exact required desktop (1440x900) and phone (390x844).
    sanitized_journeys = []
    for journey in persona_spec.get("journeys") or []:
        if not isinstance(journey, dict):
            return _hold_receipt(scope, ["invalid_visual_journey"], manifest_sha256=manifest_sha)
        viewport = journey.get("viewport") or {}
        width = viewport.get("width") if isinstance(viewport, dict) else None
        if type(width) is not int or width not in (1440, 390):
            return _hold_receipt(scope, ["unsupported_viewport"], manifest_sha256=manifest_sha)
        clean = {k: v for k, v in journey.items() if k != "required_controls"}
        clean["viewport"] = {"width": width, "height": 900 if width == 1440 else 844}
        sanitized_journeys.append(clean)
    trusted_spec = {
        **{k: v for k, v in persona_spec.items() if k != "required_controls"},
        "required_controls": manifest["required_controls"],
        "journeys": sanitized_journeys,
    }

    if beta_eval_fn is None:
        from sov_workflow.beta_tester import run_beta_evaluation
        beta_eval_fn = run_beta_evaluation

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    json_out = out_path / "beta_report.json"
    html_out = out_path / "beta_report.html"
    res = beta_eval_fn(
        program_code=program_code,
        repo_slug=repo_slug,
        uat_url=uat_url,
        uat_auth_file=uat_auth_file,
        persona_spec=trusted_spec,
        agent_url=agent_url,
        agent_token=agent_token,
        html_out=html_out,
        json_out=json_out,
        screenshots_dir=out_path / "shots",
        select_family=select_family,
        select_model=select_model,
        select_review_tier=select_review_tier,
        builder_family=builder_family,
        build_id=target_sha,
        reference_desktop=manifest["references"]["desktop"],
        reference_phone=manifest["references"]["phone"],
        require_reference=True,
        separate_view_calls=True,
    )
    images = res.get("images") or []
    for m in images:
        if m.get("role") == "capture" and m.get("view") in ("desktop", "phone"):
            scope[m["view"]] = str(m.get("sha256") or "")

    hold_reasons = list(res.get("hold_reasons") or [])
    telemetry: dict[str, Any] = {}
    if json_out.is_file():
        try:
            telemetry = (json.loads(json_out.read_text(encoding="utf-8"))).get("telemetry") or {}
        except ValueError:
            hold_reasons.append("invalid_beta_report_json")
    ctrl_errs = _verify_control_coverage(telemetry, manifest["required_controls"])
    for err in ctrl_errs:
        if err not in hold_reasons:
            hold_reasons.append(err)

    reviewer_family = str(res.get("reviewer_family") or "").strip().lower()
    if (not reviewer_family or reviewer_family == scope["builder_family"]) and "reviewer_not_independent" not in hold_reasons:
        hold_reasons.append("reviewer_not_independent")

    images_received = (
        {"desktop", "phone"} <= {m.get("view") for m in images if m.get("role") == "capture"}
        and {"desktop", "phone"} <= {m.get("view") for m in images if m.get("role") == "reference"}
    )
    if not images_received and "missing_visual_evidence" not in hold_reasons:
        hold_reasons.append("missing_visual_evidence")

    matched = str(res.get("reference_match") or "") == "match"
    verdict = str(res.get("verdict") or "BLOCK_RELEASE")
    journeys_passed = bool(telemetry.get("journeys")) and all(
        isinstance(j, dict) and j.get("ok") is True for j in telemetry["journeys"]
    )
    ok = (
        res.get("execution_ok") is True
        and res.get("release_eligible") is True
        and not hold_reasons
        and matched
        and journeys_passed
        and images_received
        and verdict in ("SHIP_IT", "POLISH_NEEDED")
    )
    return {
        "schema": "sov-shell.visual-release-receipt/1",
        "ok": ok,
        "release_eligible": ok,
        "matched": matched,
        "journeys_passed": journeys_passed,
        "images_received": images_received,
        "verdict": verdict,
        "reviewer_family": reviewer_family,
        "scope": scope,
        "hold_reasons": hold_reasons,
        "controls_manifest_sha256": manifest_sha,
        "view_call_ids": dict(res.get("view_call_ids") or {}),
    }


def run_visual_release_graph(
    *,
    target_sha: str,
    visual_fn: Callable[[str], dict[str, Any]],
    promote_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Minimal graph guard mirroring 39f04b9a release_flow.py: promote only on verified visual receipt."""
    receipt = visual_fn(target_sha)
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("release_eligible") is not True:
        reasons = list((receipt or {}).get("hold_reasons") or ["visual_gate_failed"])
        return {"promoted": False, "status": "held", "hold_reasons": reasons, "receipt": receipt}
    if (receipt.get("scope") or {}).get("target_sha") != target_sha:
        return {"promoted": False, "status": "held", "hold_reasons": ["target_sha_mismatch"], "receipt": receipt}
    promoted = promote_fn(target_sha, receipt)
    return {"promoted": True, "status": "promoted", "hold_reasons": [], "receipt": receipt, "promote_result": promoted}
