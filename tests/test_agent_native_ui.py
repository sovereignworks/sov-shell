"""Behavioral UI tests executing the real Shell JavaScript in Node against mocked DOM/fetch/SSE."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.web import create_app

_NODE_HARNESS = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const scriptSrc = fs.readFileSync(process.env.SHELL_SCRIPT_PATH, "utf8");
const ids = new Map();

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...cs) { cs.forEach(c => this.set.add(c)); }
  remove(...cs) { cs.forEach(c => this.set.delete(c)); }
  toggle(c, force) {
    if (force === undefined) { this.set.has(c) ? this.set.delete(c) : this.set.add(c); }
    else if (force) this.set.add(c);
    else this.set.delete(c);
  }
  contains(c) { return this.set.has(c); }
}

class FakeEl {
  constructor(id = "") {
    this.id = id;
    this.value = "";
    this.checked = true;
    this.textContent = "";
    this._innerHTML = "";
    this.disabled = false;
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.classList = new ClassList(this);
    this.listeners = new Map();
    this.children = [];
  }
  set innerHTML(html) {
    this._innerHTML = String(html);
    this.children = [];
    for (const m of this._innerHTML.matchAll(/id="([^"]+)"/g)) {
      if (!ids.has(m[1])) ids.set(m[1], new FakeEl(m[1]));
    }
    for (const m of this._innerHTML.matchAll(/data-sel-undo="(\d+)"/g)) {
      const btn = new FakeEl();
      btn.dataset.selUndo = m[1];
      this.children.push(btn);
    }
    for (const m of this._innerHTML.matchAll(/data-sid="([^"]+)"/g)) {
      const item = new FakeEl();
      item.dataset.sid = m[1];
      this.children.push(item);
    }
  }
  get innerHTML() { return this._innerHTML; }
  addEventListener(type, fn) {
    const arr = this.listeners.get(type) || [];
    arr.push(fn);
    this.listeners.set(type, arr);
  }
  async trigger(type, ev = {}) {
    ev.target = ev.target || this;
    for (const fn of this.listeners.get(type) || []) await fn(ev);
  }
  querySelectorAll(sel) {
    if (sel === "[data-sel-undo]") return this.children.filter(c => c.dataset.selUndo !== undefined);
    if (sel === ".list-item") return this.children.filter(c => c.dataset.sid !== undefined);
    return [];
  }
}

function getEl(id) {
  if (!ids.has(id)) ids.set(id, new FakeEl(id));
  return ids.get(id);
}

const esInstances = [];
class FakeEventSource {
  constructor(url) { this.url = url; this.listeners = new Map(); esInstances.push(this); }
  addEventListener(type, fn) {
    const arr = this.listeners.get(type) || [];
    arr.push(fn);
    this.listeners.set(type, arr);
  }
  emit(type, payload) {
    const ev = { data: JSON.stringify(payload || {}) };
    for (const fn of this.listeners.get(type) || []) fn(ev);
  }
}

const requests = [];
let delayNextWorkAGet = false;
let releaseWorkAGet = null;

function makeBundle(workId, title, inc1 = 1, inc2 = 1) {
  return {
    work: { id: workId, title, doc_type: "novel", target_words: 80000, genre: "Mystery", authors: ["A. Writer"], trim_size: "6x9", paper_stock: "cream", estimated_pages: 100, spine_width_in: 0.25 },
    lifecycle: { current_stage: "planning", unlocked_stage: "planning", draft_number: 1, active_percent: 50, active_checks: [], stages: [{ id: "prewriting", state: "completed", locked: false }, { id: "planning", state: "current", locked: false }], outline_styles: {} },
    sections: [
      { id: "s1", title: "Scene One", act_title: "Act I", chapter_title: "Ch 1", beat_type: "scene", word_count: 10, prose: "Alpha prose", include_in_edition: inc1, swain: {} },
      { id: "s2", title: "Scene Two", act_title: "Act I", chapter_title: "Ch 1", beat_type: "scene", word_count: 12, prose: "Beta prose", include_in_edition: inc2, swain: {} },
    ],
    entries: [], milestones: [], scrapbook: [], diagnostics: [], undo_available: false, redo_available: false,
  };
}

let bundleA = makeBundle("wA", "Work Alpha");
const bundleB = makeBundle("wB", "Work Beta");

async function fakeFetch(url, init = {}) {
  const method = (init.method || "GET").toUpperCase();
  const body = init.body ? JSON.parse(init.body) : undefined;
  requests.push({ method, url, body });
  const ok = data => ({ ok: true, status: 200, statusText: "OK", json: async () => data });

  if (url === "/api/vault/home") {
    return ok({ author: { pen_name: "A. Writer", co_authors: [] }, status: { packs: [], pending_approvals: [] }, works: [{ id: "wA", title: "Work Alpha", doc_type: "novel", phase: "planning", authors: ["A. Writer"], word_count: 22, estimated_pages: 1, milestone_count: 0 }] });
  }
  if (url === "/api/vault/works/wA") {
    if (delayNextWorkAGet) {
      delayNextWorkAGet = false;
      await new Promise(resolve => { releaseWorkAGet = resolve; });
    }
    return ok({ bundle: bundleA });
  }
  if (url === "/api/vault/works/wB") return ok({ bundle: bundleB });
  if (url.startsWith("/api/vault/sections/") && method === "PATCH") {
    const sid = url.split("/").pop();
    bundleA = makeBundle("wA", "Work Alpha", sid === "s1" ? (body.patch.include_in_edition ? 1 : 0) : bundleA.sections[0].include_in_edition, sid === "s2" ? (body.patch.include_in_edition ? 1 : 0) : bundleA.sections[1].include_in_edition);
    return ok({ bundle: bundleA });
  }
  if (url === "/api/ui-state" && method === "PUT") return ok({ ok: true, ui_state: body });
  if (url === "/api/vault/works/wA/export-to-codex" && method === "POST") {
    return ok({ ok: true, work_id: "wA", story_id: 9, imported_scenes: 2, word_count: 22 });
  }
  if (url === "/api/commands/codex.list_stories") return ok({ ok: true, gateway: { ok: true, result: { stories: [{ story_id: 9, title: "Work Alpha" }] } } });
  if (url === "/api/commands/codex.get_story") {
    return ok({
      ok: true,
      gateway: {
        ok: true,
        result: {
          story_id: 9, title: "Work Alpha", units: [{ unit_id: 1 }],
          history: [
            { changeset_id: "cs_2", status: "applied", actor_type: "agent", actor_id: "codex:astra", transaction_id: "transaction_2026_02", summary: "Rewrite Scene 2" },
            { changeset_id: "cs_1", status: "applied", actor_type: "agent", actor_id: "codex:astra", transaction_id: "transaction_2026_01", summary: "Rewrite Scene 2" },
          ],
        },
      },
    });
  }
  if (url === "/api/commands/codex.list_snapshots") {
    return ok({ ok: true, gateway: { ok: true, result: { snapshots: [{ snapshot_id: 4, scene_id: 1, label: "Before AI edit", word_count: 10, prose_version: 1 }] } } });
  }
  if (url === "/api/commands/codex.selective_undo") {
    return ok({
      ok: true,
      gateway: {
        ok: true,
        result: {
          reverted_count: 1, preserved_count: 1,
          preserved_human_edits: [{ title: "Scene Two", reason: "Human edited prose", agent_after_text: "AI draft", current_text: "Human revision" }],
        },
      },
    });
  }
  return ok({ ok: true });
}

const document = {
  getElementById: getEl,
  querySelector: () => new FakeEl(),
  querySelectorAll: () => [],
};
const sandbox = {
  document, window: {}, fetch: fakeFetch, EventSource: FakeEventSource,
  localStorage: { getItem: () => "{}", setItem: () => {} },
  alert: () => {}, prompt: () => null, console, setTimeout, clearTimeout,
  encodeURIComponent, JSON, Date, Set, Map, Promise, Array, Object, Number, String, Boolean, Error,
};
vm.createContext(sandbox);
vm.runInContext(scriptSrc + "\nglobalThis.__state = state;", sandbox);

(async () => {
  const flushMicrotasks = () => new Promise(r => setTimeout(r, 30));
  await flushMicrotasks();

  // 1. SSE EventSource connected and Live Sync pill turns green on open
  assert.strictEqual(esInstances.length, 1);
  assert.strictEqual(esInstances[0].url, "/api/events");
  esInstances[0].onopen();
  assert(getEl("liveSyncPill").textContent.includes("Live Sync"));

  // 2. Open Work A -> syncs PUT /api/ui-state
  await sandbox.openWork("wA");
  await flushMicrotasks();
  const uiPuts = requests.filter(r => r.method === "PUT" && r.url === "/api/ui-state");
  assert(uiPuts.some(r => r.body.active_work_id === "wA" && r.body.selected_section_id === "s1"));

  // 3. Uncheck Include in Reader Edition, switch sections, then open Bible -> flushes Swain PATCH without losing edits
  const incBox = getEl("swIncludeEdition");
  incBox.checked = false;
  await incBox.trigger("change", { target: incBox });
  assert.strictEqual(sandbox.__state.swainDirty, true);
  const secItems = getEl("sectionsList").querySelectorAll(".list-item");
  assert.strictEqual(secItems.length, 2);
  await secItems[1].trigger("click");
  const patches1 = requests.filter(r => r.method === "PATCH" && r.url === "/api/vault/sections/s1");
  assert.strictEqual(patches1.length, 1);
  assert.strictEqual(patches1[0].body.patch.include_in_edition, false);
  assert.strictEqual(sandbox.__state.activeSectionId, "s2");
  assert.strictEqual(sandbox.__state.swainDirty, false);

  // Switch back to s1 -> persisted include_in_edition=false stays unchecked
  await getEl("sectionsList").querySelectorAll(".list-item")[0].trigger("click");
  assert.strictEqual(getEl("swIncludeEdition").checked, false);

  // Also verify opening Bible flushes dirty Swain edits
  incBox.checked = true;
  await incBox.trigger("change", { target: incBox });
  await getEl("btnToggleBible").trigger("click");
  assert.strictEqual(requests.filter(r => r.method === "PATCH" && r.url === "/api/vault/sections/s1").length, 2);
  assert.strictEqual(sandbox.__state.swainDirty, false);

  // 4. Read-only SSE command while dirty does NOT trigger false externalUpdateBanner
  getEl("externalUpdateBanner").classList.add("hidden");
  sandbox.setSwainDirty(true);
  esInstances[0].emit("command_executed", { event_type: "command_executed", command: "codex.list_stories", scope: "" });
  assert.strictEqual(getEl("externalUpdateBanner").classList.contains("hidden"), true);

  // 5. Mutating SSE command while dirty DOES show externalUpdateBanner without clobbering unsaved prose
  getEl("secProse").value = "Unsaved human words";
  sandbox.setProseDirty(true);
  esInstances[0].emit("command_executed", { event_type: "command_executed", command: "codex.write_unit_prose", scope: "book:9" });
  assert.strictEqual(getEl("externalUpdateBanner").classList.contains("hidden"), false);
  assert.strictEqual(getEl("secProse").value, "Unsaved human words");

  // 6. Export to Codex flushes dirty Swain + edition toggle BEFORE calling /export-to-codex
  sandbox.setProseDirty(false);
  incBox.checked = false;
  await incBox.trigger("change", { target: incBox });
  await getEl("btnCodexSyncModal").trigger("click");
  await flushMicrotasks();
  const beforeLen = requests.length;
  await getEl("btnExportToCodex").trigger("click");
  await flushMicrotasks();
  const exportSeq = requests.slice(beforeLen).map(r => `${r.method} ${r.url}`);
  const patchIdx = exportSeq.indexOf("PATCH /api/vault/sections/s1");
  const expIdx = exportSeq.indexOf("POST /api/vault/works/wA/export-to-codex");
  assert(patchIdx >= 0 && expIdx > patchIdx, `Expected PATCH before export, got ${JSON.stringify(exportSeq)}`);

  // 7. Selective Undo modal shows full distinct tx IDs, submits exact changeset_ids, and renders side-by-side diff-grid
  const actHtml = getEl("codexActivityArea").innerHTML;
  assert(actHtml.includes("#transaction_2026_02") && actHtml.includes("#transaction_2026_01"));
  const undoButtons = getEl("codexActivityArea").querySelectorAll("[data-sel-undo]");
  assert.strictEqual(undoButtons.length, 2);
  await undoButtons[0].trigger("click");
  await flushMicrotasks();
  const undoReq = requests.find(r => r.url === "/api/commands/codex.selective_undo");
  assert(undoReq, "expected codex.selective_undo POST");
  assert.deepStrictEqual(undoReq.body.arguments.changeset_ids, ["cs_2"]);
  assert.strictEqual(undoReq.body.arguments.mode, "selective");
  assert(getEl("codexActivityArea").innerHTML.includes("diff-grid"));
  assert(getEl("codexActivityArea").innerHTML.includes("Human revision"));

  // 8. In-flight SSE refresh for Work A cannot overwrite newly opened Work B
  sandbox.setSwainDirty(false);
  sandbox.setProseDirty(false);
  delayNextWorkAGet = true;
  esInstances[0].emit("command_executed", { event_type: "command_executed", command: "codex.write_unit_prose", scope: "book:9" });
  await new Promise(r => setTimeout(r, 300));
  assert(releaseWorkAGet, "expected delayed Work A SSE refresh in flight");
  await sandbox.openWork("wB");
  assert.strictEqual(sandbox.__state.activeWorkId, "wB");
  assert.strictEqual(sandbox.__state.bundle.work.id, "wB");
  releaseWorkAGet();
  await flushMicrotasks();
  assert.strictEqual(sandbox.__state.activeWorkId, "wB");
  assert.strictEqual(sandbox.__state.bundle.work.id, "wB");

  console.log(JSON.stringify({ ok: true, requests: requests.length }));
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


def test_shell_agent_native_ui_behaviors_in_node(tmp_path: Path) -> None:
    """Execute the real rendered Shell JS to verify SSE, UI state, Swain/edition flush, and Selective Undo."""
    if not shutil.which("node"):
        pytest.skip("node binary unavailable")

    app = create_app(data_dir=tmp_path / "shell_ui_data")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        html = client.get("/").text
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
    assert scripts, "expected inline Shell <script> block"
    # Validate syntax first, then run full behavioral harness.
    syn = subprocess.run(
        ["node", "--check"], input=scripts[-1], text=True, capture_output=True, check=False
    )
    assert syn.returncode == 0, f"JS syntax error: {syn.stderr}"

    script_file = tmp_path / "shell_script.js"
    script_file.write_text(scripts[-1], encoding="utf-8")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "SHELL_SCRIPT_PATH": str(script_file)}
    proc = subprocess.run(
        ["node", "-e", _NODE_HARNESS], env=env, text=True, capture_output=True, check=False
    )
    assert proc.returncode == 0, (
        f"Node UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
