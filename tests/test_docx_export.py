"""Tests for whole-story .docx export with chapters, scene breaks, and italics/bold."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def _new_client(tmp_path: Path) -> tuple[Any, Any, str]:
    from fastapi.testclient import TestClient

    from sov_shell.web import create_app

    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app, base_url="http://127.0.0.1")
    client.get("/")
    return app, client, app.state.csrf_token


def test_export_work_docx_chapters_italics_and_scene_breaks(tmp_path: Path) -> None:
    _app, client, csrf = _new_client(tmp_path)
    headers = {"X-Sov-Shell-Token": csrf}

    created = client.post(
        "/api/vault/works",
        headers=headers,
        json={"title": "Harbor & Fog", "doc_type": "novel"},
    ).json()["bundle"]
    wid = created["work"]["id"]

    # Chapter 1 with two scenes (testing scene break + *italics*, _italics_, **bold**, XML escaping)
    client.post(
        f"/api/vault/works/{wid}/sections",
        headers=headers,
        json={
            "title": "Opening",
            "chapter_title": "Chapter 1: Storm Warning",
            "prose": "Mara whispered, *keep the lantern lit* before the gale.\n\nShe checked _the brass ledger_ & noted **two ships**.",
        },
    )
    client.post(
        f"/api/vault/works/{wid}/sections",
        headers=headers,
        json={
            "title": "Dockside",
            "chapter_title": "Chapter 1: Storm Warning",
            "prose": "The bell rang ***three times*** across the shoal.",
        },
    )
    # Chapter 2 with a sequel prose block + an excluded planning note
    client.post(
        f"/api/vault/works/{wid}/sections",
        headers=headers,
        json={
            "title": "The Reckoning",
            "chapter_title": "Chapter 2: Low Tide",
            "prose": "Dawn broke cold over Saltmarsh.",
            "swain": {"sequel_prose": "She knew *nothing* would stay buried."},
        },
    )
    client.post(
        f"/api/vault/works/{wid}/sections",
        headers=headers,
        json={
            "title": "Secret Planning Note",
            "chapter_title": "Chapter 99: Excluded",
            "prose": "DO_NOT_EXPORT_THIS_NOTE",
            "include_in_edition": False,
        },
    )

    resp = client.get(f"/api/vault/works/{wid}/export/docx")
    assert resp.status_code == 200
    assert (
        resp.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert 'filename="Harbor-Fog.docx"' in resp.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
        names = set(zf.namelist())
        assert {
            "[Content_Types].xml",
            "_rels/.rels",
            "word/_rels/document.xml.rels",
            "word/styles.xml",
            "word/document.xml",
        }.issubset(names)
        doc_root = ET.fromstring(zf.read("word/document.xml"))
        # Confirm styles.xml is also well-formed XML.
        ET.fromstring(zf.read("word/styles.xml"))

    paras = doc_root.findall(".//w:body/w:p", W_NS)
    headings = [
        "".join(t.text or "" for t in p.findall(".//w:t", W_NS))
        for p in paras
        if p.find("./w:pPr/w:pStyle[@w:val='Heading1']", W_NS) is not None
    ]
    assert headings == ["Chapter 1: Storm Warning", "Chapter 2: Low Tide"]

    # Chapter 2 starts with a pageBreakBefore.
    ch2_p = [
        p
        for p in paras
        if "".join(t.text or "" for t in p.findall(".//w:t", W_NS)) == "Chapter 2: Low Tide"
    ][0]
    assert ch2_p.find("./w:pPr/w:pageBreakBefore", W_NS) is not None

    # Check italic runs (*keep the lantern lit*, _the brass ledger_, ***three times***, *nothing*).
    italic_texts = [
        "".join(t.text or "" for t in r.findall("./w:t", W_NS))
        for r in doc_root.findall(".//w:r", W_NS)
        if r.find("./w:rPr/w:i", W_NS) is not None
    ]
    assert "keep the lantern lit" in italic_texts
    assert "the brass ledger" in italic_texts
    assert "three times" in italic_texts
    assert "nothing" in italic_texts

    # Check bold runs (**two ships**, ***three times***).
    bold_texts = [
        "".join(t.text or "" for t in r.findall("./w:t", W_NS))
        for r in doc_root.findall(".//w:r", W_NS)
        if r.find("./w:rPr/w:b", W_NS) is not None
    ]
    assert "two ships" in bold_texts
    assert "three times" in bold_texts

    full_text = "\n".join("".join(t.text or "" for t in p.findall(".//w:t", W_NS)) for p in paras)
    assert "Harbor & Fog" in full_text
    assert "• • •" in full_text
    assert "DO_NOT_EXPORT_THIS_NOTE" not in full_text


def test_export_docx_button_flushes_and_navigates_in_node() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        return
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
function makeClassList(init = []) {
  const s = new Set(init);
  return { add: (...c) => c.forEach(x => s.add(x)), remove: (...c) => c.forEach(x => s.delete(x)), contains: x => s.has(x), toggle: (x, f) => (f === undefined ? (s.has(x) ? (s.delete(x), false) : (s.add(x), true)) : (f ? s.add(x) : s.delete(x), Boolean(f))) };
}
const els = {};
function getEl(id) {
  if (!els[id]) {
    const ls = {};
    els[id] = { id, value: "", textContent: "", innerHTML: "", checked: false, className: "", style: {}, dataset: {}, classList: makeClassList(id === "btnExportDocx" ? ["hidden"] : []), setAttribute: () => {}, getAttribute: () => null, addEventListener: (e, fn) => { (ls[e] = ls[e] || []).push(fn); }, querySelectorAll: () => [], querySelector: () => null, trigger: async (e, ev = {}) => { for (const fn of ls[e] || []) await fn({ target: els[id], ...ev }); } };
  }
  return els[id];
}
let navigated = "";
let patched = false;
const bundle = { work: { id: "w1", title: "Saltmarsh", doc_type: "novel", phase: "drafting", authors: ["A. Writer"], trim_size: "6x9", paper_stock: "cream", estimated_pages: 10, spine_width_in: 0.1 }, lifecycle: { current_stage: "drafting", unlocked_stage: "drafting", draft_number: 1, stages: [], checklist: [] }, sections: [{ id: "s1", work_id: "w1", title: "Chapter 1", act_title: "Act I", prose: "Base.", word_count: 1, version: "v1", swain: {} }], world: { id: "wd1", name: "Coast", entries: [] }, milestones: [], scrapbook: [], diagnostics: [] };
const ctx = vm.createContext({
  console, Date, JSON, Math, Object, Array, String, Number, Boolean, Promise, Set, Map, Error, encodeURIComponent,
  setTimeout: () => 1, clearTimeout: () => {}, localStorage: { getItem: () => null, setItem: () => {} },
  alert: () => {}, confirm: () => true, prompt: () => "",
  EventSource: class { close() {} addEventListener() {} },
  window: { addEventListener: () => {}, location: { assign: u => { navigated = u; } } },
  document: { body: { classList: makeClassList() }, visibilityState: "visible", addEventListener: () => {}, getElementById: getEl, querySelector: () => null, querySelectorAll: () => [] },
  fetch: async (url, opts = {}) => {
    if (url === "/api/vault/home") return { ok: true, status: 200, json: async () => ({ ok: true, is_operator: false, author: { pen_name: "A. Writer", co_authors: [] }, works: [], worlds: [], status: { packs: [], pending_approvals: [] } }) };
    if (url === "/api/vault/works/w1") return { ok: true, status: 200, json: async () => ({ ok: true, bundle }) };
    if (opts.method === "PATCH") { patched = true; return { ok: true, status: 200, json: async () => ({ ok: true, section: bundle.sections[0], bundle }) }; }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
});
vm.runInContext(m[1], ctx);
(async () => {
  assert.strictEqual(getEl("btnExportDocx").classList.contains("hidden"), true);
  await ctx.openWork("w1");
  assert.strictEqual(getEl("btnExportDocx").classList.contains("hidden"), false);
  getEl("secProse").value = "Updated with *italics*.";
  await getEl("secProse").trigger("input");
  await getEl("btnExportDocx").trigger("click");
  assert.strictEqual(patched, true, "must flush unsaved prose before export");
  assert.strictEqual(navigated, "/api/vault/works/w1/export/docx");
})().catch(e => { console.error(e); process.exit(1); });
"""
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", harness, str(html_path)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"Node docx button test failed:\n{proc.stdout}\n{proc.stderr}"
