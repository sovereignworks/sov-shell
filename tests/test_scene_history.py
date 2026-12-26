"""Tests for self-serve per-scene version history & non-destructive restore."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_NODE_HISTORY_HARNESS = r"""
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

let restoreButtons = [];
const els = {};
function getEl(id) {
  if (!els[id]) {
    const attrs = {};
    const listeners = {};
    els[id] = {
      id, value: "", textContent: "", innerHTML: "", checked: false, className: "",
      style: {}, dataset: {}, classList: makeClassList(id === "modalBg" ? ["hidden"] : []),
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: k => attrs[k],
      addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
      querySelectorAll: sel => (sel === "[data-restore-ver]" ? restoreButtons : []),
      querySelector: () => null,
      trigger: async (ev, e = {}) => { for (const fn of listeners[ev] || []) await fn({ target: els[id], ...e }); },
    };
  }
  return els[id];
}

let curProse = "Today's rewritten scene.";
const restoreCalls = [];
function makeBundle() {
  return {
    work: { id: "w1", title: "Saltmarsh", doc_type: "novel", phase: "drafting", authors: ["A. Writer"], trim_size: "6x9", paper_stock: "cream", estimated_pages: 10, spine_width_in: 0.1 },
    lifecycle: { current_stage: "drafting", unlocked_stage: "drafting", draft_number: 1, stages: [], checklist: [] },
    sections: [
      { id: "s1", work_id: "w1", title: "Scene 1", act_title: "Act I", prose: curProse, word_count: 3, updated_at: "2026-12-25T02:00:00+00:00", version: "v2", swain: {} },
    ],
    world: { id: "wd1", name: "Coast", entries: [] },
    milestones: [], scrapbook: [], diagnostics: [],
  };
}

const ctx = {
  console, Date, JSON, Math, Object, Array, String, Number, Boolean, Promise, Set, Map, Error,
  encodeURIComponent,
  setTimeout: () => 1,
  clearTimeout: () => {},
  localStorage: { getItem: () => null, setItem: () => {} },
  alert: () => {},
  confirm: () => true,
  prompt: () => "",
  EventSource: class { close() {} addEventListener() {} },
  window: { addEventListener: () => {} },
  document: {
    body: { classList: makeClassList() },
    visibilityState: "visible",
    addEventListener: () => {},
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    if (url === "/api/vault/home") {
      return { ok: true, status: 200, json: async () => ({ ok: true, is_operator: false, author: { pen_name: "A. Writer", co_authors: [] }, works: [], worlds: [], status: { packs: [], pending_approvals: [] } }) };
    }
    if (url === "/api/vault/works/w1") {
      return { ok: true, status: 200, json: async () => ({ ok: true, bundle: makeBundle() }) };
    }
    if (url === "/api/vault/sections/s1/history") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          section_id: "s1",
          versions: [
            { version_id: "current", created_at: "2026-12-25T02:00:00+00:00", summary: "Current version", title: "Scene 1", prose: "Today's rewritten scene.", sequel_prose: "", word_count: 3, is_current: true },
            { version_id: "u:2:before", created_at: "2026-12-24T19:00:00+00:00", summary: "Original version", title: "Scene 1", prose: "Yesterday's golden draft.", sequel_prose: "", word_count: 3, is_current: false },
          ],
        }),
      };
    }
    if (opts.method === "POST" && url === "/api/vault/sections/s1/history/restore") {
      const body = JSON.parse(opts.body);
      restoreCalls.push(body);
      curProse = "Yesterday's golden draft.";
      return { ok: true, status: 200, json: async () => ({ ok: true, section: makeBundle().sections[0], bundle: makeBundle() }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
};

const sctx = vm.createContext(ctx);
vm.runInContext(m[1], sctx);

(async () => {
  await sctx.openWork("w1");
  assert.strictEqual(getEl("secProse").value, "Today's rewritten scene.");

  const btnListeners = {};
  const fakeRestoreBtn = {
    disabled: false,
    getAttribute: k => (k === "data-restore-ver" ? "u:2:before" : null),
    addEventListener: (ev, fn) => { (btnListeners[ev] = btnListeners[ev] || []).push(fn); },
    click: async () => { for (const fn of btnListeners.click || []) await fn({}); },
  };
  restoreButtons = [fakeRestoreBtn];

  await sctx.openSectionHistoryModal();
  assert.strictEqual(getEl("modalBg").classList.contains("hidden"), false, "history modal should open");
  assert(getEl("modalBody").innerHTML.includes("Yesterday&#39;s golden draft."));

  await fakeRestoreBtn.click();
  assert.strictEqual(restoreCalls.length, 1);
  assert.strictEqual(restoreCalls[0].version_id, "u:2:before");
  assert.strictEqual(getEl("secProse").value, "Yesterday's golden draft.");
  assert.strictEqual(getEl("modalBg").classList.contains("hidden"), true, "modal closes after restore");
  assert(getEl("proseSaveStatus").textContent.includes("Restored version"));
})().catch(e => { console.error(e); process.exit(1); });
"""


def _new_client(tmp_path: Path) -> tuple[Any, Any, str]:
    from fastapi.testclient import TestClient

    from sov_shell.web import create_app

    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app, base_url="http://127.0.0.1")
    client.get("/")
    return app, client, app.state.csrf_token


def test_scene_history_lists_and_restores_yesterday_non_destructively(tmp_path: Path) -> None:
    app, client, csrf = _new_client(tmp_path)
    headers = {"X-Sov-Shell-Token": csrf}

    # Add a second scene so we also verify edits in Scene 2 don't pollute Scene 1's history.
    sec1_orig = client.get("/api/vault/works/work_saltmarsh").json()["bundle"]["sections"][0]
    sec1_id = sec1_orig["id"]
    sec2 = client.post(
        "/api/vault/works/work_saltmarsh/sections",
        headers=headers,
        json={"title": "Scene 2", "prose": "Other scene prose."},
    ).json()["section"]

    # Day 1 save on Scene 1.
    r1 = client.patch(
        f"/api/vault/sections/{sec1_id}",
        headers=headers,
        json={"patch": {"prose": "Yesterday's version of Chapter 1."}},
    )
    assert r1.status_code == 200
    # Unrelated edit on Scene 2.
    assert (
        client.patch(
            f"/api/vault/sections/{sec2['id']}",
            headers=headers,
            json={"patch": {"prose": "Scene 2 updated today."}},
        ).status_code
        == 200
    )
    # Day 2 overwrite on Scene 1.
    r2 = client.patch(
        f"/api/vault/sections/{sec1_id}",
        headers=headers,
        json={"patch": {"prose": "Today's draft that the writer regrets."}},
    )
    assert r2.status_code == 200

    # List Scene 1 history: must include today's current, yesterday's version, and original seed — NOT Scene 2!
    hist = client.get(f"/api/vault/sections/{sec1_id}/history")
    assert hist.status_code == 200
    versions = hist.json()["versions"]
    proses = [v["prose"] for v in versions]
    assert proses[0] == "Today's draft that the writer regrets."
    assert versions[0]["is_current"] is True
    assert "Yesterday's version of Chapter 1." in proses
    assert sec1_orig["prose"] in proses
    assert "Scene 2 updated today." not in proses

    # Restore yesterday's version by version_id -> Scene 1 restored, Scene 2 untouched, SSE broadcast sent!
    yest = next(v for v in versions if v["prose"] == "Yesterday's version of Chapter 1.")
    rest = client.post(
        f"/api/vault/sections/{sec1_id}/history/restore",
        headers=headers,
        json={"version_id": yest["version_id"]},
    )
    assert rest.status_code == 200
    assert rest.json()["section"]["prose"] == "Yesterday's version of Chapter 1."
    evts = [e for e in app.state.event_bus.since(0) if e["event_type"] == "section_updated"]
    assert evts and evts[-1]["command"] == "vault.restore_section_version"

    # Verify Scene 2 was NOT rolled back AND today's overwritten draft is STILL preserved in history!
    bundle = client.get("/api/vault/works/work_saltmarsh").json()["bundle"]
    sec2_after = next(s for s in bundle["sections"] if s["id"] == sec2["id"])
    assert sec2_after["prose"] == "Scene 2 updated today."
    hist2 = client.get(f"/api/vault/sections/{sec1_id}/history").json()["versions"]
    assert hist2[0]["prose"] == "Yesterday's version of Chapter 1."
    assert any(v["prose"] == "Today's draft that the writer regrets." for v in hist2)

    # Cross-section isolation: cannot restore Scene 1 using a version_id from Scene 2.
    sec2_hist = client.get(f"/api/vault/sections/{sec2['id']}/history").json()["versions"]
    sec2_old = next(v for v in sec2_hist if not v["is_current"])
    bad = client.post(
        f"/api/vault/sections/{sec1_id}/history/restore",
        headers=headers,
        json={"version_id": sec2_old["version_id"]},
    )
    assert bad.status_code == 404


def test_scene_history_modal_in_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", _NODE_HISTORY_HARNESS, str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node history UI test failed:\n{proc.stdout}\n{proc.stderr}"
