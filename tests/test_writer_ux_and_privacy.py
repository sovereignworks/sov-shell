"""Tests for writer UX (phone layout, save feedback, writer-vs-operator top bar) and neutral byline settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.cli import _build_parser
from sov_shell.web import create_app


def test_default_byline_from_env_setting_and_neutral_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_DEFAULT_PEN_NAME", raising=False)
    monkeypatch.delenv("SOV_SHELL_DEFAULT_CO_AUTHORS", raising=False)
    app_default = create_app(data_dir=tmp_path / "default_data")
    with TestClient(app_default, base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        home = client.get("/api/vault/home").json()
        assert home["author"]["pen_name"] == "A. Writer"
        assert home["author"]["co_authors"] == []
        saltmarsh = next(w for w in home["works"] if w["id"] == "work_saltmarsh")
        assert saltmarsh["authors"] == ["A. Writer"]

    monkeypatch.setenv("SOV_SHELL_DEFAULT_PEN_NAME", "N. Penname")
    monkeypatch.setenv("SOV_SHELL_DEFAULT_CO_AUTHORS", "R. Collaborator, T. Editor")
    app_custom = create_app(data_dir=tmp_path / "custom_data")
    with TestClient(app_custom, base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        home = client.get("/api/vault/home").json()
        assert home["author"]["pen_name"] == "N. Penname"
        assert home["author"]["co_authors"] == ["R. Collaborator", "T. Editor"]
        saltmarsh = next(w for w in home["works"] if w["id"] == "work_saltmarsh")
        assert saltmarsh["authors"] == ["N. Penname", "R. Collaborator", "T. Editor"]


def test_operator_chrome_hidden_for_writers_and_shown_for_operators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOV_SHELL_TRUSTED_IDENTITY_HEADER", "Tailscale-User-Login")
    monkeypatch.setenv("SOV_SHELL_OPERATOR_USERS", "ops@example.test")
    app = create_app(data_dir=tmp_path / "op_data")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        html = client.get("/").text
        assert 'id="btnOpenFilmStudio" class="hidden"' in html
        assert 'id="btnOpenInbox" class="hidden"' in html
        assert 'id="approvalBadge" class="pill ok hidden"' in html
        assert 'id="mToggleTools"' in html
        assert 'id="proseSaveStatus"' in html
        assert "Cromwell" not in html
        assert "Needs Mark Approval" not in html
        assert "Needs owner approval" in html

        writer_home = client.get(
            "/api/vault/home", headers={"Tailscale-User-Login": "writer@example.test"}
        ).json()
        assert writer_home["is_operator"] is False

        anon_home = client.get("/api/vault/home").json()
        assert anon_home["is_operator"] is False

        op_home = client.get(
            "/api/vault/home", headers={"Tailscale-User-Login": "ops@example.test"}
        ).json()
        assert op_home["is_operator"] is True


def test_cli_approve_by_has_no_default_name() -> None:
    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["approve", "cfm_123"])
    parsed = parser.parse_args(["approve", "cfm_123", "--by", "owner"])
    assert parsed.by == "owner"


_NODE_WRITER_UX_HARNESS = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
assert(m, "missing script block");

function makeClassList(init = []) {
  const set = new Set(init);
  return {
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, force) => { const on = force === undefined ? !set.has(c) : Boolean(force); on ? set.add(c) : set.delete(c); return on; },
    contains: c => set.has(c),
  };
}
const els = {};
function getEl(id) {
  if (!els[id]) {
    const attrs = {};
    const listeners = {};
    els[id] = {
      id, value: "", textContent: "", innerHTML: "", checked: false, className: "",
      style: {}, dataset: {}, classList: makeClassList(),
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
const body = { classList: makeClassList() };
let failPatch = false;
let patchCalls = [];
let homeIsOperator = false;
const bundle = {
  work: { id: "w1", title: "Saltmarsh", doc_type: "novel", phase: "drafting", authors: ["A. Writer"], trim_size: "6x9", paper_stock: "cream", estimated_pages: 10, spine_width_in: 0.1 },
  lifecycle: { current_stage: "drafting", unlocked_stage: "drafting", draft_number: 1, stages: [], checklist: [] },
  sections: [
    { id: "s1", title: "Scene 1", act_title: "Act I", prose: "Initial.", word_count: 1, swain: {} },
    { id: "s2", title: "Scene 2", act_title: "Act I", prose: "Second.", word_count: 1, swain: {} },
  ],
  world: { id: "wd1", name: "Coast", entries: [] },
  milestones: [], scrapbook: [], diagnostics: [],
};
const ctx = {
  console, Date, JSON, Math, Object, Array, String, Number, Boolean, Promise, Set, Map, Error,
  encodeURIComponent,
  setTimeout: (fn, ms) => { const id = nextTimerId++; timers.set(id, { fn, ms }); return id; },
  clearTimeout: id => { timers.delete(id); },
  localStorage: { getItem: () => null, setItem: () => {} },
  alert: () => {},
  confirm: () => true,
  prompt: () => "",
  EventSource: class { close() {} addEventListener() {} },
  document: {
    body,
    getElementById: getEl,
    querySelector: () => getEl("_q"),
    querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    if (url === "/api/vault/home") {
      return { ok: true, json: async () => ({ ok: true, is_operator: homeIsOperator, author: { pen_name: "A. Writer", co_authors: [] }, works: [bundle.work], worlds: [], status: { packs: [], pending_approvals: [] } }) };
    }
    if (url.startsWith("/api/vault/works/")) {
      return { ok: true, json: async () => ({ ok: true, bundle }) };
    }
    if (method === "PATCH" && url.includes("/api/vault/sections/")) {
      const parsed = JSON.parse(opts.body);
      patchCalls.push({ url, prose: parsed.patch.prose });
      if (failPatch) return { ok: false, statusText: "Service Unavailable", json: async () => ({ detail: "offline" }) };
      const sec = bundle.sections.find(s => url.endsWith("/" + s.id));
      if (sec) sec.prose = parsed.patch.prose;
      return { ok: true, json: async () => ({ ok: true, bundle }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
};
ctx.window = ctx;
const sctx = vm.createContext(ctx);
vm.runInContext(m[1], sctx);

(async () => {
  // 1. Writer hides operator chrome; operator reveals it.
  await sctx.loadHome();
  for (const id of ["btnOpenFilmStudio", "btnOpenInbox", "approvalBadge"]) {
    assert.strictEqual(getEl(id).classList.contains("hidden"), true, id + " must be hidden for writer");
  }
  homeIsOperator = true;
  await sctx.loadHome();
  for (const id of ["btnOpenFilmStudio", "btnOpenInbox", "approvalBadge"]) {
    assert.strictEqual(getEl(id).classList.contains("hidden"), false, id + " must show for operator");
  }

  // 2. Mobile toggle flips body class and aria-expanded.
  await getEl("mToggleTools").trigger("click");
  assert.strictEqual(body.classList.contains("mobile-tools-open"), true);
  assert.strictEqual(getEl("mToggleTools").getAttribute("aria-expanded"), "true");
  await getEl("mToggleTools").trigger("click");
  assert.strictEqual(body.classList.contains("mobile-tools-open"), false);
  assert.strictEqual(getEl("mToggleTools").getAttribute("aria-expanded"), "false");

  // 3. Typing marks Unsaved + schedules 2.2s auto-save; manual Save clears timer and shows Saved <time>.
  await sctx.openWork("w1");
  getEl("secProse").value = "Manual saved line.";
  await getEl("secProse").trigger("input");
  assert.strictEqual(getEl("proseSaveStatus").textContent, "Unsaved");
  assert.strictEqual(timers.size, 1, "expected pending auto-save timer");
  await getEl("btnSaveSec").trigger("click");
  assert.strictEqual(timers.size, 0, "manual save must clear pending auto-save timer");
  assert(getEl("proseSaveStatus").textContent.startsWith("Saved "), getEl("proseSaveStatus").textContent);
  assert.strictEqual(getEl("proseSaveStatus").getAttribute("role"), "status");
  assert.strictEqual(getEl("btnSaveSec").textContent, "Save Prose");

  // 4. Typing without clicking Save runs auto-save timer and shows Saved <time>.
  getEl("secProse").value = "Auto saved line.";
  await getEl("secProse").trigger("input");
  assert.strictEqual(timers.size, 1);
  const [[tid, job]] = [...timers.entries()];
  assert.strictEqual(job.ms, 2200);
  timers.delete(tid);
  job.fn();
  await vm.runInContext("proseSave.pending", sctx);
  assert(getEl("proseSaveStatus").textContent.startsWith("Saved "), getEl("proseSaveStatus").textContent);
  assert.strictEqual(patchCalls[patchCalls.length - 1].prose, "Auto saved line.");

  // 5. Failed save shows alert error, preserves text and dirty state.
  failPatch = true;
  getEl("secProse").value = "Offline text kept.";
  await getEl("secProse").trigger("input");
  const [[tid2, job2]] = [...timers.entries()];
  timers.delete(tid2);
  job2.fn();
  await vm.runInContext("proseSave.pending", sctx).catch(() => undefined);
  assert(getEl("proseSaveStatus").textContent.includes("Save failed"), getEl("proseSaveStatus").textContent);
  assert.strictEqual(getEl("proseSaveStatus").getAttribute("role"), "alert");
  assert.strictEqual(getEl("secProse").value, "Offline text kept.");
  assert.strictEqual(getEl("btnSaveSec").textContent, "Save Prose *");

  // 6. Switching to a different section resets save status to hidden.
  failPatch = false;
  vm.runInContext('state.activeSectionId = "s2"', sctx);
  sctx.renderWorkspace(bundle);
  assert.strictEqual(getEl("proseSaveStatus").className, "pill hidden");
  assert.strictEqual(getEl("proseSaveStatus").textContent, "");
})().catch(e => { console.error(e); process.exit(1); });
"""


def test_writer_autosave_status_error_and_chrome_in_node() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html_path = Path(__file__).resolve().parents[1] / "sov_shell" / "static" / "index.html"
    proc = subprocess.run(
        [node, "-e", _NODE_WRITER_UX_HARNESS, str(html_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node writer UX test failed:\n{proc.stdout}\n{proc.stderr}"
