"""Conversational Pantser-to-Plotter Story Coach: real sov-agent /v1/calls bridge + Proposal Cards."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from sov_expert.state import StateStore

from sov_shell.lifecycle import apply_outline_style_op, atomic_batch

_PROPOSAL_FENCE_RE = re.compile(r"```codex-proposals\s*(\[[\s\S]*?\])\s*```", re.IGNORECASE)
_VALID_KINDS = frozenset(
    {
        "vision_patch",
        "outline_style",
        "character_sheet",
        "locale_sheet",
        "outline_beat",
        "swain_backfill",
        "command",
    }
)
_VISION_KEYS = frozenset(
    {
        "title",
        "subtitle",
        "doc_type",
        "target_words",
        "genre",
        "mice",
        "premise",
        "logline",
        "universal_truth",
        "emotional_arc",
        "pinned_ending",
        "outline_style",
    }
)


def _validated_coach_url(raw_url: str) -> str:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return raw_url.strip().rstrip("/")
    if parsed.scheme == "https" and host.endswith(".ts.net"):
        return raw_url.strip().rstrip("/")
    raise PermissionError("SOV_COACH_AGENT_URL must target loopback http or tailnet https")


def _http_json(
    url: str, token: str, *, payload: dict[str, Any] | None = None, timeout: int = 65
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - validated loopback/ts.net URL
        return json.loads(resp.read().decode("utf-8"))


def _format_coach_result(
    body: dict[str, Any], lane: str, model_hint: str
) -> tuple[bool, str, dict[str, Any]]:
    st, ans = (
        str(body.get("state") or ""),
        str(body.get("answer") or body.get("output") or "").strip(),
    )
    ok = st in ("done", "succeeded") and bool(ans)
    reply = (
        ans
        if ok
        else (
            str(body.get("error") or "").strip() or f"Story Coach call failed ({st or 'unknown'})."
        )
    )
    return (
        ok,
        ans,
        {
            "lane": lane,
            "mode": "coach_pro_agent",
            "model": str(body.get("model") or model_hint or "claude-opus-5-5"),
            "reply": reply,
            "tool_result": {
                "ok": ok,
                "client": body.get("client"),
                "state": st,
                "error": "" if ok else reply,
            },
        },
    )


def run_coach_pro_turn(
    *,
    state: StateStore,
    session_id: str,
    lane: str,
    message: str,
    agent_url: str,
    token_file: str,
    model_hint: str = "",
) -> dict[str, Any]:
    """Call scoped sov-agent POST /v1/calls (zero workspace) for high-end Story Coach reasoning."""
    base, tok_path = _validated_coach_url(agent_url), Path(token_file)
    if not tok_path.is_file() or not (token := tok_path.read_text(encoding="utf-8").strip()):
        raise PermissionError("High-end Story Coach token file is missing or empty")
    selector: dict[str, Any] = (
        json.loads(model_hint)
        if model_hint.startswith("{")
        else {"alias": model_hint or "blueprint_architect"}
    )
    timeout_s = int(os.environ.get("SOV_COACH_TIMEOUT_S", "120"))
    state.append_turn(session_id, "user", lane, message[:4000])
    body = _http_json(
        f"{base}/v1/calls",
        token,
        payload={
            "schema_version": 1,
            "prompt": message,
            "select": selector,
            "wait_s": min(55.0, float(timeout_s)),
            "timeout_s": timeout_s,
        },
        timeout=65,
    )
    call_id, deadline = (
        str(body.get("id") or body.get("call_id") or ""),
        time.monotonic() + max(10, timeout_s - 50),
    )
    while call_id and body.get("state") in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(1.5)
        body = _http_json(f"{base}/v1/calls/{call_id}", token, timeout=15)
    ok, answer_text, result = _format_coach_result(body, lane, model_hint)
    if ok:
        state.append_turn(session_id, "assistant", lane, answer_text[:4000])
    return result


def _summarize_work_state(bundle: dict[str, Any]) -> list[str]:
    w, lc = bundle["work"], bundle["lifecycle"]
    entries = bundle.get("entries") or []
    chars = [e["name"] for e in entries if e.get("entry_type") == "character"][:12]
    locs = [e["name"] for e in entries if e.get("entry_type") == "location"][:12]
    checks = [
        f"{'DONE' if c['ok'] else 'MISSING'}: {c['label']}" for c in lc.get("active_checks", [])
    ]
    beats = [
        f"- [{s.get('act_title')}/{s.get('chapter_title')}·{s.get('beat_type', 'scene')}] "
        f"{s.get('title')}: {s.get('beat_goal') or '(unset)'}"
        for s in (bundle.get("sections") or [])[:12]
    ]
    return [
        f"WORK: {w.get('title')} | Format: {w.get('doc_type')} ({w.get('target_words')}w) | Genre: {w.get('genre') or '(unset)'} | Stage: {lc.get('current_stage')} (Draft {lc.get('draft_number')}) | Outline: {lc.get('outline_style') or '(unset)'}",
        f"PREMISE: {w.get('premise') or '(missing)'} | LOGLINE: {w.get('logline') or '(missing)'}",
        f"UNIVERSAL TRUTH: {w.get('universal_truth') or '(missing)'} | PINNED ENDING: {w.get('pinned_ending') or '(unset)'}",
        f"CHECKLIST: {' | '.join(checks)}",
        f"CHARACTERS ({len(chars)}): {', '.join(chars) or '(none)'} | LOCALES ({len(locs)}): {', '.join(locs) or '(none)'}",
        "OUTLINE BEATS:\n" + ("\n".join(beats) if beats else "(none yet)"),
    ]


def build_story_coach_prompt(
    bundle: dict[str, Any], user_prompt: str, history: list[dict[str, Any]] | None = None
) -> str:
    """Build a conversational Pantser-to-Plotter Fiction Story Coach prompt with live gaps & proposal schema."""
    lines = [
        "ROLE: SovereignWorks Pantser-to-Plotter Fiction Story Coach.",
        "STYLE: Warm, incisive, conversational editor. Reply in clean, scannable Markdown (headings, bold, bullets).",
        "MISSION: Guide the writer from any spark (ending, character, setting, or idea) into a complete fiction blueprint.",
        "- Check MISSING items below and ask 1–3 focused, inspiring craft questions at a time for: Format & Target Length (short_story 1.5k-7.5k, novelette 7.5k-17.5k, novella 17.5k-40k, novel 50k-110k, epic_novel 110k+), Genre, Basic Plot (Premise & Logline), Deep Meaning / Universal Truth, Core Characters (want/flaw/wound/voice), Scene Locales (real era facts or fictional atmosphere), and Outline Style (seven_point, three_act, save_the_cat, heros_journey, romancing_the_beat, plot_casting, short_story_5beat).",
        "- Whenever the writer gives concrete story details OR asks for suggestions, append ONE fenced JSON block at the end:",
        "```codex-proposals",
        '[{"kind":"vision_patch","title":"Set Format, Genre & Basics","summary":"...","payload":{"doc_type":"novella","target_words":28000,"genre":"Historical Mystery","premise":"...","logline":"...","universal_truth":"...","pinned_ending":"...","outline_style":"seven_point"}},{"kind":"character_sheet","title":"Add Character: Name","summary":"...","payload":{"name":"...","summary":"Role, want, flaw, wound, voice"}},{"kind":"locale_sheet","title":"Add Locale: Place","summary":"...","payload":{"name":"...","truth_mode":"real_fact","timeline_date":"1923","summary":"Sights, sounds, smells, rules"}},{"kind":"outline_beat","title":"Add Scene: ...","summary":"...","payload":{"act_title":"Act I","chapter_title":"Chapter 1","beat_type":"scene","title":"...","beat_goal":"...","pov":"...","location":"...","swain":{"goal":"...","conflict":"...","disaster":"..."}}}]',
        "```",
        "Only emit grounded proposals; omit the block if purely asking questions.",
        "",
        *_summarize_work_state(bundle),
    ]
    if history:
        turns = [
            f"{str(t.get('role', 'user')).upper()}: {str(t.get('content', ''))[:450]}"
            for t in history[-6:]
        ]
        lines.append("RECENT CONVERSATION:\n" + "\n".join(turns))
    lines.append(f"\nAUTHOR SAYS:\n{user_prompt}")
    return "\n".join(lines)


def _normalize_proposal(idx: int, item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or "").strip()
    payload = item.get("payload")
    if kind not in _VALID_KINDS or not isinstance(payload, dict):
        return None
    return {
        "id": f"prop_{idx + 1}",
        "kind": kind,
        "title": str(item.get("title") or kind.replace("_", " ").title())[:140],
        "summary": str(item.get("summary") or "")[:360],
        "payload": payload,
    }


def parse_coach_proposals(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip optional ```codex-proposals JSON fence cleanly from Markdown reply and validate entries."""
    m = _PROPOSAL_FENCE_RE.search(raw_text or "")
    if not m:
        return (raw_text or "").strip(), []
    clean_md = _PROPOSAL_FENCE_RE.sub("", raw_text).strip()
    try:
        items = json.loads(m.group(1))
    except ValueError:
        return clean_md or raw_text.strip(), []
    if not isinstance(items, list):
        return clean_md, []
    valid = [
        p for idx, it in enumerate(items[:8]) if (p := _normalize_proposal(idx, it)) is not None
    ]
    return clean_md or "I prepared structured proposals for your book below.", valid


def _apply_bible_entry(vault: Any, world_id: str, kind: str, payload: dict[str, Any]) -> None:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("proposal_missing_name")
    vault.add_world_entry(
        world_id,
        truth_mode=str(payload.get("truth_mode") or "fictional_canon"),
        entry_type="character" if kind == "character_sheet" else "location",
        name=name,
        summary=str(payload.get("summary") or ""),
        timeline_date=str(payload.get("timeline_date") or ""),
        sources=list(payload.get("sources") or []),
    )


def _apply_outline_beat(vault: Any, work_id: str, payload: dict[str, Any]) -> None:
    sw = payload.get("swain") if isinstance(payload.get("swain"), dict) else None
    vault.add_section(
        work_id,
        title=str(payload.get("title") or "").strip() or "New Scene",
        beat_goal=str(payload.get("beat_goal") or ""),
        pov=str(payload.get("pov") or ""),
        location=str(payload.get("location") or ""),
        timeline_date=str(payload.get("timeline_date") or ""),
        act_title=str(payload.get("act_title") or "Act I"),
        chapter_title=str(payload.get("chapter_title") or "Chapter 1"),
        beat_type=str(payload.get("beat_type") or "scene"),
        swain=sw,
    )


def work_revision(bundle: dict[str, Any]) -> str:
    sec_sig = ",".join(
        f"{s.get('id')}:{s.get('updated_at') or ''}" for s in (bundle.get("sections") or [])
    )
    return f"{bundle['work'].get('updated_at') or ''}|{sec_sig}"


def _apply_swain_backfill(vault: Any, work_id: str, payload: dict[str, Any]) -> None:
    sec_id, sw = str(payload.get("section_id") or "").strip(), payload.get("swain")
    if not sec_id or not isinstance(sw, dict):
        raise ValueError("swain_backfill_requires_section_and_swain")
    if not any(s.get("id") == sec_id for s in vault.get_work_bundle(work_id).get("sections") or []):
        raise PermissionError(f"section_not_in_work:{sec_id}")
    vault.update_section(sec_id, {"swain": sw})


def _validate_generic_command(
    host: Any, payload: dict[str, Any]
) -> tuple[str, dict[str, Any], str]:
    if host is None:
        raise ValueError("command_proposal_requires_host")
    tool, args, scope = (
        str(payload.get("tool") or "").strip(),
        payload.get("arguments"),
        str(payload.get("scope") or ""),
    )
    if not tool or not isinstance(args, dict):
        raise ValueError("command_proposal_requires_tool_and_arguments")
    host.scopes.validate_call(tool, args, scope)
    return tool, args, scope


def _apply_generic_command(host: Any, payload: dict[str, Any]) -> dict[str, Any]:
    tool, args, scope = _validate_generic_command(host, payload)
    res = host.call_tool(tool, args, scope=scope)
    if not res.get("ok"):
        raise ValueError(str(res.get("error") or res.get("status") or "command_failed"))
    return res


def _compensate_command(
    host: Any, tool: str, args: dict[str, Any], scope: str, res: dict[str, Any]
) -> None:
    inner = res.get("result") if isinstance(res.get("result"), dict) else {}
    cs_id = res.get("changeset_id") or inner.get("changeset_id")
    if (
        tool.startswith("codex.")
        and (sid := args.get("story_id") or inner.get("story_id"))
        and cs_id
    ):
        host.call_tool(
            "codex.undo", {"story_id": sid, "expected_changeset_id": cs_id}, scope=f"book:{sid}"
        )
    elif tool.startswith("cover."):
        pid = args.get("project_id") or (inner.get("project") or {}).get("project_id")
        if pid:
            host.call_tool("cover.undo", {"project_id": pid}, scope=f"cover:{pid}")
    elif tool.startswith("publish.") and (rid := args.get("release_id") or inner.get("release_id")):
        host.call_tool(
            "publish.undo",
            {"release_id": rid, **({"expected_changeset_id": cs_id} if cs_id else {})},
            scope=f"release:{rid}",
        )


def _run_command_proposals(
    vault: Any, work_id: str, host: Any, cmd_items: list[dict[str, Any]], had_vault_ops: bool
) -> None:
    applied: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = []
    try:
        for prop in cmd_items:
            tool, args, scope = _validate_generic_command(host, prop["payload"])
            applied.append((tool, args, scope, _apply_generic_command(host, prop["payload"])))
    except Exception:
        for tool, args, scope, res in reversed(applied):
            _compensate_command(host, tool, args, scope, res)
        if had_vault_ops:
            vault.undo(scope=f"work:{work_id}")
        raise


def apply_coach_proposal(
    vault: Any, work_id: str, proposal: dict[str, Any], *, host: Any = None
) -> dict[str, Any]:
    """Atomically apply one author-approved Story Coach Proposal Card into the Unified Vault or Command Bus."""
    kind, payload = str(proposal.get("kind") or "").strip(), proposal.get("payload")
    if kind not in _VALID_KINDS or not isinstance(payload, dict):
        raise ValueError(f"invalid_proposal:{kind}")
    world_id = str(vault.get_work_bundle(work_id)["work"]["world_id"])
    {
        "vision_patch": lambda: vault.update_work(
            work_id, {k: v for k, v in payload.items() if k in _VISION_KEYS and v not in (None, "")}
        ),
        "outline_style": lambda: apply_outline_style_op(
            vault,
            work_id,
            str(payload.get("style") or payload.get("outline_style") or "").strip(),
            seed_beats=bool(payload.get("seed_beats", True)),
        ),
        "character_sheet": lambda: _apply_bible_entry(vault, world_id, kind, payload),
        "locale_sheet": lambda: _apply_bible_entry(vault, world_id, kind, payload),
        "outline_beat": lambda: _apply_outline_beat(vault, work_id, payload),
        "swain_backfill": lambda: _apply_swain_backfill(vault, work_id, payload),
        "command": lambda: _apply_generic_command(host, payload),
    }[kind]()
    return vault.get_work_bundle(work_id)


def _validate_proposal_batch(
    work_id: str, items: list[dict[str, Any]], host: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if any(
        isinstance(p, dict) and p.get("work_id") and str(p["work_id"]) != work_id for p in items
    ):
        raise PermissionError("proposal_work_id_mismatch")
    vault_items, cmd_items = [], []
    for prop in items:
        if isinstance(prop, dict) and prop.get("kind") == "command":
            if not isinstance(prop.get("payload"), dict):
                raise ValueError("invalid_proposal:command")
            tool, _, _ = _validate_generic_command(host, prop["payload"])
            if len(items) > 1 and not tool.startswith(("codex.", "cover.", "publish.")):
                raise ValueError(f"non_atomic_command_in_batch:{tool}")
            cmd_items.append(prop)
        else:
            vault_items.append(prop)
    return vault_items, cmd_items


def apply_coach_proposals_atomic(
    vault: Any,
    work_id: str,
    proposals: list[dict[str, Any]],
    *,
    expected_revision: str | None = None,
    host: Any = None,
) -> dict[str, Any]:
    """Apply 1..N approved Story Coach proposals atomically (Vault first, validated commands second)."""
    items = proposals[:8]
    revs = ([expected_revision] if expected_revision else []) + [
        str(p["base_revision"]) for p in items if isinstance(p, dict) and p.get("base_revision")
    ]
    vault_items, cmd_items = _validate_proposal_batch(work_id, items, host)
    summary = (
        f"Applied {len(items)} Story Coach proposals"
        if len(items) > 1
        else f"Applied proposal: {items[0].get('title', items[0].get('kind', 'update'))}"
    )
    if vault_items or revs:
        with atomic_batch(vault, f"work:{work_id}", summary):
            if revs and set(revs) != {work_revision(vault.get_work_bundle(work_id))}:
                raise ValueError("stale_proposal_revision")
            for prop in vault_items:
                apply_coach_proposal(vault, work_id, prop, host=host)
    if cmd_items:
        _run_command_proposals(vault, work_id, host, cmd_items, bool(vault_items))
    return vault.get_work_bundle(work_id)
