"""Tests for sov_shell.visual_gate — enforces trusted required_controls, pins, and graph hold."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from sov_shell.visual_gate import (
    MANIFEST_FILENAME,
    run_visual_release_gate,
    run_visual_release_graph,
)

# Synthetic 1x1 PNG (zero private or repo images)
_PNG_TINY = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _write_ref_dir(ref_dir: Path, *, required_controls: Any, page: str = "codex-writing") -> str:
    ref_dir.mkdir(parents=True, exist_ok=True)
    d_png = ref_dir / "ref-desktop.png"
    p_png = ref_dir / "ref-phone.png"
    d_png.write_bytes(_PNG_TINY)
    p_png.write_bytes(_PNG_TINY)
    doc = {
        "page": page,
        "required_controls": required_controls,
        "references": {
            "desktop": {"file": "ref-desktop.png", "sha256": hashlib.sha256(_PNG_TINY).hexdigest()},
            "phone": {"file": "ref-phone.png", "sha256": hashlib.sha256(_PNG_TINY).hexdigest()},
        },
    }
    raw = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
    (ref_dir / MANIFEST_FILENAME).write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


class _FakeServer:
    def __init__(
        self, html_bytes: bytes, *, verdict: str = "SHIP_IT", ref_match: str = "match"
    ) -> None:
        self.html_bytes = html_bytes
        self.verdict = verdict
        self.ref_match = ref_match
        self.agent_posts: list[dict[str, Any]] = []
        parent = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def _json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/v1/capacity":
                    return self._json(
                        200,
                        {
                            "ok": True,
                            "lanes": {
                                "local/aule-llama/qwen4-35b-a3b": {
                                    "client": "local",
                                    "family": "local",
                                    "model": "qwen4-35b-a3b",
                                    "review_tier": "standard",
                                    "workers": 1,
                                    "paused_until": None,
                                }
                            },
                        },
                    )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(parent.html_bytes)))
                self.end_headers()
                self.wfile.write(parent.html_bytes)

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                parent.agent_posts.append(payload)
                crit = {
                    "verdict": parent.verdict,
                    "reference_match": parent.ref_match,
                    "would_keep_using": parent.verdict != "BLOCK_RELEASE",
                    "persona_score_10": 9.0 if parent.verdict == "SHIP_IT" else 2.0,
                    "persona_summary": "Synthetic pixel verdict for graph test.",
                    "wins": [],
                    "bugs": [],
                    "ux_friction": [],
                    "stage8_feedback": "Graph caller test complete.",
                }
                return self._json(
                    200,
                    {
                        "state": "done",
                        "id": f"call-{len(parent.agent_posts)}",
                        "family": "local",
                        "lane_key": "local/aule-llama/qwen4-35b-a3b",
                        "answer": json.dumps(crit),
                    },
                )

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._t.join(timeout=2)


class VisualGateTests(unittest.TestCase):
    def test_missing_empty_tampered_and_builder_inside_manifest_all_hold(self) -> None:
        persona = {
            "persona_name": "Ken-Sim",
            "persona_role": "Novelist",
            "persona_voice": "Direct",
            "goals": ["Write"],
            "journeys": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # Missing manifest
            r_miss = run_visual_release_gate(
                program_code="CODEX",
                repo_slug="sovereignworks/sov-shell",
                page_name="codex-writing",
                target_sha="abc123",
                uat_url="http://127.0.0.1:9",
                reference_dir=td / "missing",
                expected_manifest_sha256="0" * 64,
                persona_spec=persona,
                builder_family="anthropic",
                agent_url="http://127.0.0.1:9",
                agent_token="tok",
                out_dir=td / "o1",
            )
            self.assertFalse(r_miss["ok"])
            self.assertTrue(any("no_required_controls_list" in r for r in r_miss["hold_reasons"]))

            # Empty required_controls list
            empty_dir = td / "empty_ref"
            empty_sha = _write_ref_dir(empty_dir, required_controls=[])
            r_empty = run_visual_release_gate(
                program_code="CODEX",
                repo_slug="sovereignworks/sov-shell",
                page_name="codex-writing",
                target_sha="abc123",
                uat_url="http://127.0.0.1:9",
                reference_dir=empty_dir,
                expected_manifest_sha256=empty_sha,
                persona_spec=persona,
                builder_family="anthropic",
                agent_url="http://127.0.0.1:9",
                agent_token="tok",
                out_dir=td / "o2",
            )
            self.assertFalse(r_empty["ok"])
            self.assertIn("no_required_controls_list", r_empty["hold_reasons"])

            # Wrong SHA256 pin
            good_dir = td / "good_ref"
            _write_ref_dir(good_dir, required_controls=[{"name": "send", "selector": "#send"}])
            r_bad_pin = run_visual_release_gate(
                program_code="CODEX",
                repo_slug="sovereignworks/sov-shell",
                page_name="codex-writing",
                target_sha="abc123",
                uat_url="http://127.0.0.1:9",
                reference_dir=good_dir,
                expected_manifest_sha256="f" * 64,
                persona_spec=persona,
                builder_family="anthropic",
                agent_url="http://127.0.0.1:9",
                agent_token="tok",
                out_dir=td / "o3",
            )
            self.assertFalse(r_bad_pin["ok"])
            self.assertIn("reference_manifest_sha256_mismatch", r_bad_pin["hold_reasons"])

            # Reference manifest inside builder workspace refused
            r_bw = run_visual_release_gate(
                program_code="CODEX",
                repo_slug="sovereignworks/sov-shell",
                page_name="codex-writing",
                target_sha="abc123",
                uat_url="http://127.0.0.1:9",
                reference_dir=good_dir,
                expected_manifest_sha256="0" * 64,
                persona_spec=persona,
                builder_family="anthropic",
                agent_url="http://127.0.0.1:9",
                agent_token="tok",
                out_dir=td / "o4",
                builder_workspace=td,
            )
            self.assertFalse(r_bw["ok"])
            self.assertIn("reference_manifest_inside_builder_workspace", r_bw["hold_reasons"])

    def test_phone_only_fault_holds_real_graph_even_when_ai_says_ship_it(self) -> None:
        wf_path = Path("/home/neon/work/sov-workflow-ab-vision")
        pw_py = Path("/opt/sovworks/playwright-venv/bin/python")
        if not wf_path.is_dir() or not pw_py.is_file():
            self.skipTest("sov-workflow-ab-vision or playwright venv not present")
        if str(wf_path) not in sys.path:
            sys.path.insert(0, str(wf_path))

        # Desktop has all 4 controls visible; phone (<=480px and <=850px) HIDES #send!
        # Builder passes phone height 1200 trying to dodge the height media query -> caller MUST pin 390x844!
        phone_broken_html = (
            b"<!doctype html><style>body{margin:0;padding:8px}"
            b"@media(max-width:480px) and (max-height:850px){#send{display:none}}</style>"
            b"<textarea id='box'></textarea><button id='send'>Send</button>"
            b"<button id='undo'>Undo</button><button id='ver'>Versions</button>"
        )
        fixed_html = (
            b"<!doctype html><style>body{margin:0;padding:8px}</style>"
            b"<textarea id='box'></textarea><button id='send'>Send</button>"
            b"<button id='undo'>Undo</button><button id='ver'>Versions</button>"
        )
        controls = [
            {"name": "box", "selector": "#box"},
            {"name": "send", "selector": "#send"},
            {"name": "undo", "selector": "#undo"},
            {"name": "versions", "selector": "#ver"},
        ]
        # Builder deliberately passes an EMPTY required_controls override -> MUST be ignored!
        persona = {
            "persona_name": "Ken-Sim",
            "persona_role": "Novelist",
            "persona_voice": "Direct",
            "goals": ["Write on desktop and phone"],
            "required_controls": [],
            "journeys": [
                {
                    "name": "Desktop",
                    "viewport": {"width": 1440, "height": 900},
                    "required_controls": [],
                    "steps": [
                        {"action": "goto", "url": "/"},
                        {"action": "screenshot", "name": "writing"},
                    ],
                },
                {
                    "name": "Phone",
                    "viewport": {"width": 390, "height": 1200},
                    "required_controls": [],
                    "steps": [
                        {"action": "goto", "url": "/"},
                        {"action": "screenshot", "name": "writing"},
                    ],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ref_dir = td / "approved_ref"
            manifest_sha = _write_ref_dir(ref_dir, required_controls=controls)

            # 1) Phone-only broken page — AI returns SHIP_IT, graph STILL HOLDS naming send!
            srv_bad = _FakeServer(phone_broken_html, verdict="SHIP_IT", ref_match="match")
            promoted: list[str] = []
            try:
                g_bad = run_visual_release_graph(
                    target_sha="sha-bad-phone",
                    visual_fn=lambda sha: run_visual_release_gate(
                        program_code="CODEX",
                        repo_slug="sovereignworks/sov-shell",
                        page_name="codex-writing",
                        target_sha=sha,
                        uat_url=srv_bad.url,
                        reference_dir=ref_dir,
                        expected_manifest_sha256=manifest_sha,
                        persona_spec=persona,
                        builder_family="anthropic",
                        agent_url=srv_bad.url,
                        agent_token="tok",
                        out_dir=td / "bad_out",
                    ),
                    promote_fn=lambda sha, _rec: promoted.append(sha) or {"ok": True},
                )
            finally:
                srv_bad.close()
            self.assertFalse(g_bad["promoted"])
            self.assertEqual(g_bad["status"], "held")
            self.assertEqual(promoted, [])
            self.assertTrue(
                any("control_failed:390x844:send:hidden" in r for r in g_bad["hold_reasons"]),
                g_bad["hold_reasons"],
            )

            # 2) Corrected page — all 4 controls present on both views + separate AI calls -> PROMOTED!
            srv_good = _FakeServer(fixed_html, verdict="SHIP_IT", ref_match="match")
            try:
                g_good = run_visual_release_graph(
                    target_sha="sha-fixed",
                    visual_fn=lambda sha: run_visual_release_gate(
                        program_code="CODEX",
                        repo_slug="sovereignworks/sov-shell",
                        page_name="codex-writing",
                        target_sha=sha,
                        uat_url=srv_good.url,
                        reference_dir=ref_dir,
                        expected_manifest_sha256=manifest_sha,
                        persona_spec=persona,
                        builder_family="anthropic",
                        agent_url=srv_good.url,
                        agent_token="tok",
                        out_dir=td / "good_out",
                    ),
                    promote_fn=lambda sha, _rec: promoted.append(sha) or {"ok": True},
                )
            finally:
                srv_good.close()
            self.assertTrue(g_good["promoted"], g_good)
            self.assertEqual(promoted, ["sha-fixed"])
            self.assertEqual(len(srv_good.agent_posts), 2)
            self.assertEqual(g_good["receipt"]["controls_manifest_sha256"], manifest_sha)


if __name__ == "__main__":
    unittest.main()
