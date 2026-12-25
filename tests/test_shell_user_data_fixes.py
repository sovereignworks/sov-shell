"""Regression tests for Shell unsaved-prose auto-flush and Vault->Publishing export handoff."""

from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from sov_shell.web import create_app


def test_publish_stage_exports_saved_vault_chapter_prose_verbatim(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}
        created = client.post(
            "/api/vault/works",
            json={"title": "Harbor Bell", "doc_type": "short_story", "target_words": 4500},
            headers=headers,
        ).json()
        wid = created["bundle"]["work"]["id"]
        prose = (
            "The iron beacon tolled twice across the black harbor while Mara tightened the lantern brass "
            "and listened for the ferry horn cutting through the November fog."
        )
        sec = client.post(
            f"/api/vault/works/{wid}/sections",
            json={"title": "The Iron Beacon", "beat_type": "scene", "beat_goal": "Open at harbor"},
            headers=headers,
        ).json()["section"]
        client.patch(
            f"/api/vault/sections/{sec['id']}",
            json={"patch": {"title": "The Iron Beacon", "prose": prose}},
            headers=headers,
        )

        staged = client.post(
            f"/api/vault/works/{wid}/publish/stage",
            json={},
            headers=headers,
        )
        assert staged.status_code == 200, staged.text
        body = staged.json()
        assert body["ok"] is True

        # Verify actual compiled interior.typ AND staged EPUB3 contain the saved scene prose verbatim
        assert body["staged"]["release"]["interior"]["total_words"] >= 20
        pub_root = tmp_path / "publish_data"
        typ_files = list(pub_root.rglob("interior.typ"))
        assert typ_files, f"expected interior.typ under {pub_root}"
        assert any("across the black harbor" in p.read_text(encoding="utf-8") for p in typ_files)

        epub_files = list(pub_root.rglob("*.epub"))
        assert epub_files, f"expected staged .epub under {pub_root}"
        found_in_epub = False
        for ep in epub_files:
            with zipfile.ZipFile(ep) as zf:
                for name in zf.namelist():
                    if name.endswith((".xhtml", ".html")) and (
                        "across the black harbor" in zf.read(name).decode("utf-8", "ignore")
                    ):
                        found_in_epub = True
        assert found_in_epub, "saved Vault prose missing from staged EPUB3 chapters"
    finally:
        app.state.host.close()


def test_shell_js_auto_flushes_unsaved_prose_before_bible_and_milestone_freeze() -> None:
    node = shutil.which("node")
    assert node, "node is required to execute Shell JS regression test"
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    js_driver = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*)<\/script>/);
if (!m) throw new Error("missing inline script");

const calls = [];
let savedProse = "Initial saved sentence.";
let milestoneWords = [];

function makeBundle() {
  const wc = savedProse.trim() ? savedProse.trim().split(/\s+/).length : 0;
  return {
    work: { id: "w1", title: "Glass Harbor", doc_type: "novel", target_words: 80000, genre: "Mystery",
            premise: "p", logline: "l", universal_truth: "t", outline_style: "three_act",
            world_id: "world1", phase: "drafting", draft_number: 1, authors: ["A. Writer"],
            trim_size: "6x9", paper_stock: "cream", estimated_pages: 24, spine_width_in: 0.1 },
    world: { id: "world1", name: "Harbor World" },
    sections: [{ id: "s1", title: "Scene One", act_title: "Act I", chapter_title: "Chapter 1",
                 beat_type: "scene", beat_goal: "goal", prose: savedProse, word_count: wc, swain: {} }],
    entries: [{ id: "e1", name: "Mara", entry_type: "character", truth_mode: "fictional_canon", summary: "s" }],
    milestones: milestoneWords.map((w, i) => ({ id: "m" + i, name: "M" + i, word_count: w })),
    scrapbook: [], diagnostics: [],
    lifecycle: { current_stage: "drafting", next_stage: "revising", draft_number: 1, can_advance: true,
                 active_percent: 100, active_checks: [], outline_styles: { three_act: { name: "3-Act", summary: "s" } },
                 stages: ["prewriting","planning","drafting","revising","editing","publishing"].map(id => ({ id, state: id === "drafting" ? "current" : "completed", locked: false })) }
  };
}

class FakeEl {
  constructor(id) {
    this.id = id; this.value = ""; this.textContent = ""; this.innerHTML = "";
    this.dataset = {}; this.style = {}; this.disabled = false; this.src = "";
    this._listeners = {}; this._classes = new Set();
    this.classList = {
      toggle: (c, f) => (f === undefined ? (this._classes.has(c) ? this._classes.delete(c) : this._classes.add(c)) : (f ? this._classes.add(c) : this._classes.delete(c))),
      add: c => this._classes.add(c), remove: c => this._classes.delete(c), contains: c => this._classes.has(c)
    };
  }
  addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); }
  async trigger(ev) { for (const fn of (this._listeners[ev] || [])) await fn({ target: this }); }
  querySelectorAll() { return []; }
  querySelector() { return new FakeEl("child"); }
}

const els = new Map();
const getEl = id => { if (!els.has(id)) els.set(id, new FakeEl(id)); return els.get(id); };
const ctx = {
  console, setTimeout, clearTimeout, alert: () => {}, prompt: () => "Draft Checkpoint",
  URL: global.URL, encodeURIComponent, Math, Date, JSON, Object, Array, Set, Map, RegExp, String, Number, Boolean, Error, Promise, parseInt,
  document: { getElementById: getEl, querySelectorAll: () => [], querySelector: () => getEl("outlineCol") },
  window: {},
  fetch: async (url, opts = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    calls.push({ method, url, body });
    if (url === "/api/vault/home") return { ok: true, json: async () => ({ works: [makeBundle().work], author: { pen_name: "A. Writer", co_authors: [] } }) };
    if (url === "/api/status") return { ok: true, json: async () => ({ pending_approvals: 0, lanes: [] }) };
    if (url === "/api/vault/works/w1") return { ok: true, json: async () => ({ bundle: makeBundle() }) };
    if (method === "PATCH" && url === "/api/vault/sections/s1") {
      savedProse = body.patch.prose;
      return { ok: true, json: async () => ({ bundle: makeBundle() }) };
    }
    if (method === "POST" && url === "/api/vault/works/w1/milestones") {
      const wc = savedProse.trim().split(/\s+/).length;
      milestoneWords.push(wc);
      return { ok: true, json: async () => ({ milestone: { id: "m0", word_count: wc }, bundle: makeBundle() }) };
    }
    return { ok: true, json: async () => ({ ok: true, bundle: makeBundle() }) };
  }
};
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

(async () => {
  await ctx.openWork("w1");
  // 1. Type unsaved prose and open Story Bible WITHOUT clicking Save Prose
  const proseEl = getEl("secProse");
  proseEl.value = "Unsaved draft words before opening Story Bible.";
  await proseEl.trigger("input");
  await getEl("btnToggleBible").trigger("click");
  if (savedProse !== "Unsaved draft words before opening Story Bible.") {
    throw new Error("Lost unsaved prose on Story Bible open: " + savedProse);
  }
  await getEl("btnCloseBible").trigger("click");
  if (proseEl.value !== "Unsaved draft words before opening Story Bible.") {
    throw new Error("Textarea lost prose after closing Story Bible: " + proseEl.value);
  }

  // 2. Type more unsaved prose and click Freeze Final WITHOUT clicking Save Prose
  proseEl.value = "One two three four five six seven eight nine ten eleven twelve.";
  await proseEl.trigger("input");
  await getEl("btnFreezeFinal").trigger("click");
  if (milestoneWords[0] !== 12) {
    throw new Error("Frozen milestone missed unsaved prose, word_count=" + milestoneWords[0]);
  }
  if (proseEl.value !== "One two three four five six seven eight nine ten eleven twelve.") {
    throw new Error("Textarea lost prose after Freeze Final: " + proseEl.value);
  }
  console.log(JSON.stringify({ ok: true, savedProse, milestoneWords, patchCount: calls.filter(c => c.method === "PATCH").length }));
})().catch(e => { console.error(e.stack || e.message); process.exit(1); });
"""
    proc = subprocess.run(
        [node, "-e", js_driver, str(html_path)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"Shell JS regression failed:\n{proc.stdout}\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok"] is True
    assert data["patchCount"] == 2
    assert data["milestoneWords"] == [12]
