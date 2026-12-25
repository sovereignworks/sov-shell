"""Behavioral Node VM & backend regression tests for Infinite Codex v2.3 UI upgrades."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sov_shell.vault_routes import _build_reader_chapters

_NODE_V23_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*)<\/script>/);
assert(m, "missing inline script");

const patches = [];
let sec1 = {
  id: "s1", title: "Ping", act_title: "Opening", chapter_title: "Chapter 2",
  beat_type: "scene", beat_goal: "Classify contact", pov: "Arthur Vance",
  location: "CIC", timeline_date: "1970-10-14", prose: "Initial prose.", word_count: 2,
  swain: { goal: "Old goal", sequel_prose: "Wardroom aftermath." }
};
let sec2 = {
  id: "s2", title: "Floe", act_title: "Middle", chapter_title: "",
  beat_type: "scene", beat_goal: "Confront ice", pov: "Captain Halsey",
  location: "Bridge", timeline_date: "1970-10-14", prose: "Bridge prose.", word_count: 2,
  swain: { goal: "Hold course" }
};

function makeBundle() {
  return {
    work: { id: "w1", title: "Bell", doc_type: "short_story", target_words: 1000, genre: "Naval",
            premise: "p", logline: "l", universal_truth: "t", outline_style: "short_story_5beat",
            world_id: "world1", phase: "drafting", draft_number: 1, authors: ["A. Writer"],
            trim_size: "6x9", paper_stock: "cream", estimated_pages: 24, spine_width_in: 0.1 },
    world: { id: "world1", name: "North Atlantic" },
    sections: [sec1, sec2],
    entries: [{ id: "e1", name: "Arthur Vance", entry_type: "character", truth_mode: "fictional_canon", summary: "s" }],
    milestones: [], scrapbook: [], diagnostics: [],
    lifecycle: { current_stage: "drafting", unlocked_stage: "drafting", next_stage: "revising", draft_number: 1,
                 can_advance: true, active_percent: 100, active_checks: [], words_per_scene: 500, estimated_scenes: 2,
                 act_budgets: [{ act: "Opening", percent: 50, target_words: 500, actual_words: 2, est_scenes: 1, actual_scenes: 1 }],
                 outline_styles: { short_story_5beat: { name: "5-Beat", summary: "s" } },
                 stages: ["prewriting","planning","drafting","revising","editing","publishing"].map(id => ({ id, state: id === "drafting" ? "current" : "completed", locked: false })) }
  };
}

const staticHtml = html.replace(/<script[\s\S]*?<\/script>/g, "");
const knownIds = new Set([...staticHtml.matchAll(/\bid="([^"]+)"/g)].map(x => x[1]));
const els = new Map();
function registerHtmlIds(markup) {
  for (const hit of String(markup || "").matchAll(/\bid="([^"]+)"/g)) {
    knownIds.add(hit[1]);
  }
}

class FakeEl {
  constructor(id) {
    this.id = id; this.value = ""; this.textContent = ""; this._innerHTML = "";
    this.dataset = {}; this.style = {}; this.disabled = false; this.checked = false;
    this.scrollHeight = 140; this._listeners = {};
    this.classList = {
      _set: new Set(),
      add: (...xs) => xs.forEach(x => this.classList._set.add(x)),
      remove: (...xs) => xs.forEach(x => this.classList._set.delete(x)),
      toggle: (x, f) => { if (f === undefined) { this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x); } else if (f) this.classList._set.add(x); else this.classList._set.delete(x); },
      contains: x => this.classList._set.has(x)
    };
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v || ""); registerHtmlIds(this._innerHTML); }
  addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); }
  async trigger(ev) { for (const fn of (this._listeners[ev] || [])) await fn({ target: this, stopPropagation: () => {} }); }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}
const getEl = id => {
  if (!knownIds.has(id)) return null;
  if (!els.has(id)) els.set(id, new FakeEl(id));
  return els.get(id);
};
const ctx = {
  console, setTimeout, clearTimeout, encodeURIComponent, Math, Date, JSON, Object, Array, Set, Map, RegExp, String, Number, Boolean, Error, Promise, parseInt,
  document: { getElementById: getEl, querySelectorAll: () => [], querySelector: () => new FakeEl("outlineCol") },
  window: {},
  fetch: async (url, opts = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === "/api/vault/works/w1") return { ok: true, json: async () => ({ bundle: makeBundle() }) };
    if (method === "PATCH" && url === "/api/vault/sections/s1") {
      patches.push(body.patch);
      sec1 = { ...sec1, ...body.patch, swain: { ...sec1.swain, ...(body.patch.swain || {}) } };
      return { ok: true, json: async () => ({ bundle: makeBundle() }) };
    }
    return { ok: true, json: async () => ({ ok: true, bundle: makeBundle() }) };
  }
};
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

(async () => {
  await ctx.openWork("w1");

  // 1. POV switch detection & auto-grow behavior
  assert.strictEqual(ctx.isPovSwitch(sec1, sec2), true);
  const brk = ctx.povBreakHtml(sec1, sec2, true);
  assert(brk.includes("• • •") && brk.includes("Arthur Vance") && brk.includes("Captain Halsey"));
  const ta = getEl("secProse");
  ta.scrollHeight = 220;
  ctx.autoGrow(ta);
  assert.strictEqual(ta.style.height, "224px");

  // 2. Unsaved prose + sequel chapter break on a Chapter 2 scene flushes cleanly on view-mode switch AND picks Chapter 3 (never Chapter 2!)
  ta.value = "Updated unsaved prose before switching to Single Scene.";
  await ta.trigger("input");
  const cb = getEl("secChapBreakBeforeSeq");
  cb.checked = true;
  await cb.trigger("change");
  await getEl("btnDraftModeSingle").trigger("click");
  assert.strictEqual(sec1.prose, "Updated unsaved prose before switching to Single Scene.");
  assert.strictEqual(sec1.swain.chapter_break_before_sequel, true);
  assert.strictEqual(sec1.swain.sequel_chapter_title, "Chapter 3");

  // 3. openSceneCardModal uses modalBody (no TypeError) and #mcSave persists POV + Goal cleanly
  ctx.openSceneCardModal("s1");
  getEl("mcTitle").value = "Ping Revised";
  getEl("mcPov").value = "Lt. Vance";
  getEl("mcAct").value = "Opening";
  getEl("mcLoc").value = "CIC";
  getEl("mcDate").value = "1970-10-14";
  getEl("mcCh").value = "Chapter 2";
  getEl("mcGoal").value = "New expanded goal";
  getEl("mcSeqBreak").checked = true;
  await getEl("mcSave").trigger("click");
  assert.strictEqual(sec1.title, "Ping Revised");
  assert.strictEqual(sec1.pov, "Lt. Vance");
  assert.strictEqual(sec1.swain.goal, "New expanded goal");
  assert.notStrictEqual(sec1.swain.sequel_chapter_title, "Chapter 2");

  console.log(JSON.stringify({ ok: true, patches: patches.length, sequel_ch: sec1.swain.sequel_chapter_title }));
})().catch(e => { console.error(e.stack || e.message); process.exit(1); });
"""


def test_v23_modal_save_mode_switch_flush_autogrow_and_pov_switch() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", _NODE_V23_DRIVER, str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"v2.3 JS behavior test failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip())
    assert out["ok"] is True and out["patches"] >= 2


def test_cliffhanger_split_never_merges_even_when_sequel_title_matches_chapter_title() -> None:
    sections = [
        {
            "id": "s1",
            "chapter_title": "Chapter 2",
            "prose": "Sonar dies.",
            "include_in_edition": 1,
            "swain": {
                "sequel_prose": "Wardroom quiet.",
                "chapter_break_before_sequel": True,
                "sequel_chapter_title": "Chapter 2",
            },
        }
    ]
    chapters = _build_reader_chapters(sections)
    assert len(chapters) == 2
    assert chapters[0]["title"] == "Chapter 2"
    assert chapters[1]["title"] != "Chapter 2"
    assert "Sonar dies." in chapters[0]["markdown"]
    assert "Wardroom quiet." in chapters[1]["markdown"]
