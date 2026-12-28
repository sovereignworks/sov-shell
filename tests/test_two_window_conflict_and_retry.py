"""Tests for two-window optimistic concurrency, live idle sync, auto-retry, and close warning."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_NODE_CONFLICT_AND_RETRY_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) throw new Error("missing script tag");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cs) => cs.forEach(c => set.add(c)),
    remove: (...cs) => cs.forEach(c => set.delete(c)),
    contains: c => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
  };
}

const els = {};
function getEl(id) {
  if (!els[id]) {
    const attrs = {};
    const listeners = {};
    els[id] = {
      id, value: "", textContent: "", innerHTML: "", checked: false, className: "",
      style: {}, dataset: {}, classList: makeClassList(id === "conflictPanel" || id === "externalUpdateBanner" ? ["hidden"] : []),
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: k => attrs[k],
      addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
      querySelectorAll: () => [],
      querySelector: () => null,
      trigger: async (ev, e = {}) => { for (const fn of listeners[ev] || []) await fn({ target: els[id], ...e }); },
    };
  }
  return els[id];
}

const timers = new Map();
let nextTimerId = 1;
const winListeners = {};
const docListeners = {};
const sseListeners = {};
const sseInstances = [];
const body = { classList: makeClassList() };

let serverProse = "Base text.";
let serverVersion = "v1_initial";
let serverUpdatedAt = "2026-12-25T02:00:00+00:00";
let networkOffline = false;
let patchBodies = [];

function makeBundle() {
  return {
    work: { id: "w1", title: "Saltmarsh", doc_type: "novel", phase: "drafting", authors: ["A. Writer"], trim_size: "6x9", paper_stock: "cream", estimated_pages: 10, spine_width_in: 0.1 },
    lifecycle: { current_stage: "drafting", unlocked_stage: "drafting", draft_number: 1, stages: [], checklist: [] },
    sections: [
      { id: "s1", work_id: "w1", title: "Scene 1", act_title: "Act I", prose: serverProse, word_count: serverProse.split(/\s+/).length, updated_at: serverUpdatedAt, version: serverVersion, swain: {} },
    ],
    world: { id: "wd1", name: "Coast", entries: [] },
    milestones: [], scrapbook: [], diagnostics: [],
  };
}

class FakeEventSource {
  constructor(url) { this.url = url; sseInstances.push(this); }
  addEventListener(type, fn) { (sseListeners[type] = sseListeners[type] || []).push(fn); }
  close() {}
}

const ctx = {
  console, Date, JSON, Math, Object, Array, String, Number, Boolean, Promise, Set, Map, Error,
  encodeURIComponent,
  setTimeout: (fn, ms) => { const id = nextTimerId++; timers.set(id, { fn, ms }); return id; },
  clearTimeout: id => { timers.delete(id); },
  localStorage: { getItem: () => null, setItem: () => {} },
  alert: () => {},
  confirm: () => true,
  prompt: () => "",
  EventSource: FakeEventSource,
  window: {
    addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  },
  document: {
    body,
    visibilityState: "visible",
    addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    getElementById: getEl,
    querySelector: sel => (sel === ".outline-col" ? getEl("_outline") : null),
    querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    if (networkOffline) throw new Error("TypeError: Failed to fetch");
    if (url === "/api/vault/home") {
      return { ok: true, status: 200, json: async () => ({ ok: true, is_operator: false, author: { pen_name: "A. Writer", co_authors: [] }, works: [], worlds: [], status: { packs: [], pending_approvals: [] } }) };
    }
    if (url === "/api/vault/works/w1") {
      return { ok: true, status: 200, json: async () => ({ ok: true, bundle: makeBundle() }) };
    }
    if (opts.method === "PATCH" && url.includes("/api/vault/sections/s1")) {
      const bodyObj = JSON.parse(opts.body);
      patchBodies.push(bodyObj);
      if (bodyObj.expected_version && bodyObj.expected_version !== serverVersion) {
        return {
          ok: false,
          status: 409,
          statusText: "Conflict",
          json: async () => ({
            detail: {
              code: "section_conflict",
              message: "This scene was changed in another window.",
              current_version: serverVersion,
              server_section: makeBundle().sections[0],
            },
          }),
        };
      }
      serverProse = bodyObj.patch.prose;
      serverVersion = "v" + (patchBodies.length + 1) + "_saved";
      serverUpdatedAt = "2026-12-25T02:00:0" + Math.min(9, patchBodies.length) + "+00:00";
      return { ok: true, status: 200, json: async () => ({ ok: true, section: makeBundle().sections[0], bundle: makeBundle() }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
};

const sctx = vm.createContext(ctx);
vm.runInContext(m[1], sctx);

function fireBeforeUnload() {
  let prevented = false;
  const ev = { returnValue: undefined, preventDefault: () => { prevented = true; } };
  for (const fn of winListeners.beforeunload || []) fn(ev);
  return { prevented, returnValue: ev.returnValue };
}

(async () => {
  await sctx.openWork("w1");
  assert.strictEqual(getEl("secProse").value, "Base text.");
  assert.strictEqual(fireBeforeUnload().prevented, false, "clean page must not warn on close");

  // 1. Simulate Window 1 saving on server while Window 2 still holds v1_initial.
  serverProse = "Base text. WINDOW ONE.";
  serverVersion = "v2_window1";
  serverUpdatedAt = "2026-12-25T02:01:00+00:00";

  // Window 2 types and attempts to save -> must send expected_version=v1_initial and get 409.
  getEl("secProse").value = "Base text. WINDOW TWO.";
  await getEl("secProse").trigger("input");
  assert.strictEqual(fireBeforeUnload().prevented, true, "dirty edits must warn on close");

  await getEl("btnSaveSec").trigger("click");
  assert.strictEqual(patchBodies[0].expected_version, "v1_initial");
  assert.strictEqual(getEl("conflictPanel").classList.contains("hidden"), false, "conflict panel must be visible");
  assert(getEl("conflictServerText").textContent.includes("WINDOW ONE."));
  assert(getEl("conflictLocalText").textContent.includes("WINDOW TWO."));
  assert(getEl("proseSaveStatus").textContent.includes("Conflict"), getEl("proseSaveStatus").textContent);
  assert(!getEl("proseSaveStatus").textContent.startsWith("Saved "), "conflict must never say Saved");
  assert.strictEqual(getEl("proseSaveStatus").getAttribute("role"), "alert");
  assert.strictEqual(serverProse, "Base text. WINDOW ONE.", "server text must not be overwritten");
  assert.strictEqual(fireBeforeUnload().prevented, true, "unresolved conflict must warn on close");

  // 2. Clicking Keep Both merges BOTH texts cleanly and saves with v2_window1.
  await getEl("btnConflictKeepBoth").trigger("click");
  assert.strictEqual(getEl("conflictPanel").classList.contains("hidden"), true, "conflict panel closes after resolution");
  assert(serverProse.includes("WINDOW ONE."), "combined save must keep WINDOW ONE");
  assert(serverProse.includes("WINDOW TWO."), "combined save must keep WINDOW TWO");
  assert.strictEqual(patchBodies[1].expected_version, "v2_window1");
  assert(getEl("proseSaveStatus").textContent.startsWith("Saved "), getEl("proseSaveStatus").textContent);
  assert.strictEqual(fireBeforeUnload().prevented, false, "saved page must not warn on close");

  // 3. Idle window automatically picks up another window's save via SSE section_updated.
  serverProse = "Fresh update from Window 1.";
  serverVersion = "v9_external";
  serverUpdatedAt = "2026-12-25T02:05:00+00:00";
  for (const fn of sseListeners.section_updated || []) {
    fn({ data: JSON.stringify({ event_type: "section_updated", scope: "work:w1", detail: { section_id: "s1", version: serverVersion, updated_at: serverUpdatedAt } }) });
  }
  assert(timers.size >= 1, "expected debounced SSE refresh timer");
  for (const [tid, job] of [...timers.entries()]) {
    timers.delete(tid);
    await job.fn();
  }
  await new Promise(r => setImmediate(r));
  assert.strictEqual(getEl("secProse").value, "Fresh update from Window 1.");

  // 4. Offline save fails, keeps text, schedules auto-retry, and auto-saves on window online event.
  networkOffline = true;
  getEl("secProse").value = "Typed while offline.";
  await getEl("secProse").trigger("input");
  for (const [tid, job] of [...timers.entries()]) {
    timers.delete(tid);
    job.fn();
  }
  await vm.runInContext("proseSave.pending", sctx).catch(() => undefined);
  assert(getEl("proseSaveStatus").textContent.includes("Save failed"), getEl("proseSaveStatus").textContent);
  assert.strictEqual(getEl("secProse").value, "Typed while offline.");
  assert.strictEqual(fireBeforeUnload().prevented, true, "failed offline save must warn on close");
  assert(timers.size >= 1, "failed save must schedule automatic retry timer");

  // Restore network and fire online event -> must save automatically without clicking Save!
  networkOffline = false;
  for (const fn of winListeners.online || []) fn({});
  await vm.runInContext("proseSave.pending", sctx);
  assert.strictEqual(serverProse, "Typed while offline.");
  assert(getEl("proseSaveStatus").textContent.startsWith("Saved "), getEl("proseSaveStatus").textContent);
  assert.strictEqual(fireBeforeUnload().prevented, false, "auto-retried save clears close warning");
})().catch(e => { console.error(e); process.exit(1); });
"""


def _new_client(tmp_path: Path) -> tuple[Any, Any, str]:
    from fastapi.testclient import TestClient

    from sov_shell.web import create_app

    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app, base_url="http://127.0.0.1")
    client.get("/")
    return app, client, app.state.csrf_token


def test_section_optimistic_concurrency_and_event_broadcast(tmp_path: Path) -> None:
    app, client, csrf = _new_client(tmp_path)
    headers = {"X-Sov-Shell-Token": csrf}

    work_res = client.get("/api/vault/works/work_saltmarsh")
    assert work_res.status_code == 200
    sec0 = work_res.json()["bundle"]["sections"][0]
    sec_id = sec0["id"]
    v0 = sec0["version"]
    assert isinstance(v0, str) and len(v0) == 16

    # Window 1 saves with matching expected_version -> 200 + new version + SSE event published.
    r1 = client.patch(
        f"/api/vault/sections/{sec_id}",
        headers=headers,
        json={"patch": {"prose": sec0["prose"] + " WINDOW ONE."}, "expected_version": v0},
    )
    assert r1.status_code == 200
    v1 = r1.json()["section"]["version"]
    assert v1 != v0
    evts = [e for e in app.state.event_bus.since(0) if e["event_type"] == "section_updated"]
    assert evts and evts[-1]["scope"] == "work:work_saltmarsh"
    assert evts[-1]["detail"]["section_id"] == sec_id
    assert evts[-1]["detail"]["version"] == v1

    # Window 2 saves with stale v0 -> 409 Conflict, Window 1 text intact!
    r2 = client.patch(
        f"/api/vault/sections/{sec_id}",
        headers=headers,
        json={"patch": {"prose": sec0["prose"] + " WINDOW TWO."}, "expected_version": v0},
    )
    assert r2.status_code == 409
    detail = r2.json()["detail"]
    assert detail["code"] == "section_conflict"
    assert detail["current_version"] == v1
    assert "WINDOW ONE." in detail["server_section"]["prose"]

    # Confirm SQLite still has Window 1's text untouched.
    check = client.get("/api/vault/works/work_saltmarsh").json()["bundle"]["sections"][0]
    assert check["prose"].endswith("WINDOW ONE.")
    assert check["version"] == v1

    # Resolving conflict by saving combined text with v1 succeeds.
    combined = check["prose"] + "\n\n---\n\n" + sec0["prose"] + " WINDOW TWO."
    r3 = client.patch(
        f"/api/vault/sections/{sec_id}",
        headers=headers,
        json={"patch": {"prose": combined}, "expected_version": v1},
    )
    assert r3.status_code == 200
    assert "WINDOW ONE." in r3.json()["section"]["prose"]
    assert "WINDOW TWO." in r3.json()["section"]["prose"]


def test_conflict_idle_sync_retry_and_beforeunload_in_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", _NODE_CONFLICT_AND_RETRY_HARNESS, str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node UI test failed:\n{proc.stdout}\n{proc.stderr}"


_NODE_KEEP_BOTH_CARD_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) throw new Error("missing script tag");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cs) => cs.forEach(c => set.add(c)),
    remove: (...cs) => cs.forEach(c => set.delete(c)),
    contains: c => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) { if (set.has(c)) { set.delete(c); return false; } set.add(c); return true; }
      if (force) set.add(c); else set.delete(c); return Boolean(force);
    },
  };
}
const els = {};
function getEl(id) {
  if (!els[id]) {
    const attrs = {};
    const listeners = {};
    els[id] = {
      id, value: "", textContent: "", innerHTML: "", checked: false, className: "",
      style: {}, dataset: {}, classList: makeClassList(id === "conflictPanel" || id === "externalUpdateBanner" ? ["hidden"] : []),
      setAttribute: (k, v) => { attrs[k] = String(v); }, getAttribute: k => attrs[k],
      addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
      querySelectorAll: () => [], querySelector: () => null,
    };
  }
  return els[id];
}
let patchBodies = [];
const serverSec = {
  id: "s1", work_id: "w1", title: "Server Title", act_title: "Act II",
  beat_goal: "Server beat", pov: "Mara", location: "Harbor", timeline_date: "Day 4",
  include_in_edition: false, prose: "Server prose.", word_count: 2,
  updated_at: "2026-12-28T05:10:00+00:00", version: "v2_server",
  swain: {
    no_sequel: true, goal: "Server newer goal", conflict: "Server conflict",
    disaster: "Server disaster", emotion: "Dread", thought: "Plan",
    decision: "Wait", action_to_new_goal: "Row", day_number: "4",
    sequel_prose: "Server sequel prose.",
    chapter_break_before_sequel: true, sequel_chapter_title: "Chapter 5",
  },
};
const staleSec = {
  id: "s1", work_id: "w1", title: "Old Title", act_title: "Act I",
  beat_goal: "Old beat", pov: "Jon", location: "Inn", timeline_date: "Day 1",
  include_in_edition: true, prose: "Old prose.", word_count: 2,
  updated_at: "2026-12-28T05:00:00+00:00", version: "v1_old",
  swain: {
    no_sequel: false, goal: "Local goal", conflict: "Old conflict",
    disaster: "", emotion: "", thought: "", decision: "", action_to_new_goal: "",
    day_number: "1", sequel_prose: "Old sequel prose.",
  },
};
const ctx = {
  console, Date, JSON, Math, Object, Array, String, Number, Boolean, Promise, Set, Map, Error,
  encodeURIComponent, setTimeout: () => 1, clearTimeout: () => {},
  localStorage: { getItem: () => null, setItem: () => {} },
  alert: () => {}, confirm: () => true, prompt: () => "",
  window: { addEventListener: () => {} },
  document: {
    body: { classList: makeClassList() }, visibilityState: "visible",
    addEventListener: () => {}, getElementById: getEl, querySelector: () => null, querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    if (opts.method === "PATCH") {
      const b = JSON.parse(opts.body);
      patchBodies.push(b);
      return {
        ok: true, status: 200,
        json: async () => ({ ok: true, bundle: { work: { id: "w1" }, lifecycle: { current_stage: "drafting" }, sections: [{ ...serverSec, ...b.patch, version: "v3" }], world: { entries: [] }, milestones: [], scrapbook: [], diagnostics: [] } }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
};
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

(async () => {
  // Case 1: scene-card conflict, Keep Both MUST merge card fields AND preserve newer server sequel/metadata.
  ctx.state = vm.runInContext("state", ctx);
  vm.runInContext(`
    state.activeWorkId = "w1";
    state.activeSectionId = "s1";
    state.bundle = { work: { id: "w1" }, lifecycle: { current_stage: "drafting" }, sections: [${JSON.stringify(staleSec)}], world: { entries: [] }, milestones: [], scrapbook: [], diagnostics: [] };
    state.sectionVersions = { s1: "v1_old" };
  `, ctx);
  getEl("swTitle").value = "Old Title";
  getEl("swAct").value = "Act I";
  getEl("swGoalSum").value = "Old beat";
  getEl("swPov").value = "Jon";
  getEl("swLoc").value = "Inn";
  getEl("swDate").value = "Day 1";
  getEl("swDay").value = "1";
  getEl("swIncludeEdition").checked = true;
  getEl("swNoSequel").checked = false;
  getEl("swGoal").value = "Local goal";
  getEl("swConflict").value = "Old conflict";
  getEl("swDisaster").value = "";
  getEl("swEmotion").value = "";
  getEl("swThought").value = "";
  getEl("swDecision").value = "";
  getEl("swAction").value = "";
  getEl("secProse").value = "Old prose.";
  getEl("secSequelProse").value = "Old sequel prose.";
  getEl("secTitle").value = "Old Title";

  vm.runInContext(`showSectionConflict("card", "s1", { current_version: "v2_server", server_section: ${JSON.stringify(serverSec)} })`, ctx);
  await vm.runInContext(`resolveSectionConflict("both")`, ctx);
  assert.strictEqual(patchBodies.length, 1, "expected 1 PATCH for card keep-both");
  const pCard = patchBodies[0].patch;
  assert.strictEqual(patchBodies[0].expected_version, "v2_server");
  assert(pCard.swain.goal.includes("Server newer goal") && pCard.swain.goal.includes("Local goal"), "goal must keep both: " + pCard.swain.goal);
  assert(pCard.swain.disaster.includes("Server disaster"), "disaster must preserve server value: " + pCard.swain.disaster);
  assert(pCard.swain.sequel_prose.includes("Server sequel prose."), "sequel_prose must preserve server value: " + pCard.swain.sequel_prose);
  assert(pCard.title.includes("Server Title") && pCard.title.includes("Old Title"), "title must keep both: " + pCard.title);
  assert(!pCard.title.includes("\n"), "single-line title must not contain newline: " + pCard.title);
  assert.strictEqual(pCard.swain.day_number, "4", "unchanged local day_number must accept server day_number: " + pCard.swain.day_number);
  assert.strictEqual(pCard.swain.no_sequel, true, "server no_sequel=true must be preserved");
  assert.strictEqual(pCard.include_in_edition, false, "server include_in_edition=false must be preserved");

  // Case 2: prose conflict, Keep Both MUST preserve newer server swain card fields, POV, and sequel chapter-break!
  patchBodies = [];
  vm.runInContext(`
    state.bundle = { work: { id: "w1" }, lifecycle: { current_stage: "drafting" }, sections: [${JSON.stringify(staleSec)}], world: { entries: [] }, milestones: [], scrapbook: [], diagnostics: [] };
    state.sectionVersions = { s1: "v1_old" };
  `, ctx);
  getEl("secProse").value = "Local prose.";
  getEl("secSequelProse").value = "Local sequel prose.";
  getEl("secTitle").value = "Old Title";
  getEl("secPov").value = "Jon";
  getEl("secChapBreakBeforeSeq").checked = false;
  vm.runInContext(`showSectionConflict("prose", "s1", { current_version: "v2_server", server_section: ${JSON.stringify(serverSec)} })`, ctx);
  await vm.runInContext(`resolveSectionConflict("both")`, ctx);
  assert.strictEqual(patchBodies.length, 1, "expected 1 PATCH for prose keep-both");
  const pProse = patchBodies[0].patch;
  assert(pProse.prose.includes("Server prose.") && pProse.prose.includes("Local prose."), "prose must keep both: " + pProse.prose);
  assert.strictEqual(pProse.swain.goal, "Server newer goal", "prose keep-both must preserve server card goal: " + pProse.swain.goal);
  assert.strictEqual(pProse.swain.disaster, "Server disaster", "prose keep-both must preserve server card disaster: " + pProse.swain.disaster);
  assert(pProse.pov.includes("Mara") && pProse.pov.includes("Jon"), "prose keep-both must preserve server POV: " + pProse.pov);
  assert.strictEqual(pProse.swain.chapter_break_before_sequel, true, "prose keep-both must preserve server chapter_break_before_sequel");
  assert.strictEqual(pProse.swain.sequel_chapter_title, "Chapter 5", "prose keep-both must preserve server sequel_chapter_title");
})().catch(e => { console.error(e); process.exit(1); });
"""


def test_keep_both_preserves_newer_card_and_swain_fields_in_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", _NODE_KEEP_BOTH_CARD_HARNESS, str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Keep-both regression test failed:\n{proc.stdout}\n{proc.stderr}"
