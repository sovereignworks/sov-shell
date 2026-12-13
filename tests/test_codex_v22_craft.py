"""Infinite Codex v2.2 Writer's Studio tests: Pantser/Plotter, Unified Swain, Cliffhanger Chapters, Research Binder & Loop-Back."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sov_shell.coach import build_story_coach_prompt
from sov_shell.vault_routes import _build_reader_chapters
from sov_shell.web import create_app


@contextmanager
def _shell_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, dict[str, str], Any]]:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    app = create_app(data_dir=tmp_path / "v22_data", allowed_hosts=["testserver"])
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.get("/").status_code == 200
        headers = {"X-Sov-Shell-Token": app.state.csrf_token}
        yield client, headers, app.state.host
    finally:
        app.state.host.close()


def test_pantser_vs_plotter_and_no_upfront_bible_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, headers, _):
        created = client.post(
            "/api/vault/works",
            headers=headers,
            json={"title": "The Bell of Hyperborea", "doc_type": "short_story"},
        ).json()["bundle"]
        wid = created["work"]["id"]

        # Default plotter mode: advisory checklist (can advance without forced upfront Bible/premise lock).
        lc = created["lifecycle"]
        assert lc["writing_mode"] == "plotter"
        pre_stage = next(s for s in lc["stages"] if s["id"] == "prewriting")
        check_ids = {c["id"] for c in pre_stage["checks"]}
        assert "bible" not in check_ids
        assert lc["can_advance"] is True
        assert lc["words_per_scene"] >= 200
        assert lc["estimated_scenes"] >= 1
        assert lc["act_budgets"] and sum(a["percent"] for a in lc["act_budgets"]) == 100

        # Pantser fast-start unlocks Stage 3 Drafting immediately with just title + format,
        # while keeping Stage 5 Editorial & Stage 6 Publishing hard-locked.
        upd = client.patch(
            f"/api/vault/works/{wid}",
            headers=headers,
            json={"patch": {"writing_mode": "pantser", "phase": "drafting"}},
        )
        assert upd.status_code == 200
        bundle = upd.json()["bundle"]
        assert bundle["work"]["phase"] == "drafting"
        assert bundle["lifecycle"]["writing_mode"] == "pantser"
        assert bundle["lifecycle"]["unlocked_stage"] == "drafting"
        stages_by_id = {s["id"]: s for s in bundle["lifecycle"]["stages"]}
        assert not stages_by_id["drafting"]["locked"]
        assert stages_by_id["editing"]["locked"]
        assert stages_by_id["publishing"]["locked"]

        # Attempting to jump straight to publishing stays blocked even in Pantser mode.
        blocked = client.patch(
            f"/api/vault/works/{wid}",
            headers=headers,
            json={"patch": {"phase": "publishing"}},
        )
        assert blocked.status_code in (400, 403)


def test_act_budgets_and_blank_scene_seeding_have_no_early_chapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, headers, _):
        wid = client.post(
            "/api/vault/works",
            headers=headers,
            json={"title": "North Atlantic Watch", "doc_type": "short_story"},
        ).json()["bundle"]["work"]["id"]

        upd = client.patch(
            f"/api/vault/works/{wid}",
            headers=headers,
            json={
                "patch": {
                    "genre": "Cold War Naval Thriller",
                    "target_words": 3000,
                    "words_per_scene": 500,
                    "premise": "A destroyer sonar officer hears an impossible bronze bell under the ice.",
                }
            },
        ).json()["bundle"]
        assert upd["lifecycle"]["words_per_scene"] == 500
        assert upd["lifecycle"]["estimated_scenes"] == 6
        assert sum(a["percent"] for a in upd["lifecycle"]["act_budgets"]) == 100
        assert sum(a["target_words"] for a in upd["lifecycle"]["act_budgets"]) == 3000

        applied = client.post(
            f"/api/vault/works/{wid}/outline/apply",
            headers=headers,
            json={"style": "save_the_cat", "target_slots": 6},
        )
        assert applied.status_code == 200
        sections = applied.json()["bundle"]["sections"]
        assert len(sections) == 6
        # Stages 1-4 must NEVER prematurely force chapter headers onto newly seeded scenes.
        assert all((s.get("chapter_title") or "") == "" for s in sections)
        assert len({s["act_title"] for s in sections}) >= 3


def test_unified_swain_sequel_word_count_and_stage5_cliffhanger_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, headers, _):
        wid = client.post(
            "/api/vault/works",
            headers=headers,
            json={"title": "Midnight Hydrophone", "doc_type": "short_story"},
        ).json()["bundle"]["work"]["id"]
        client.patch(
            f"/api/vault/works/{wid}",
            headers=headers,
            json={"patch": {"writing_mode": "pantser", "phase": "drafting"}},
        )

        # Scene 1: unified Action + Sequel with Stage 5 cliffhanger chapter split between Disaster and Sequel.
        s1 = client.post(
            f"/api/vault/works/{wid}/sections",
            headers=headers,
            json={"title": "Ping at Two Hundred Fathoms", "act_title": "Act I — Setup"},
        ).json()["section"]
        action_prose = "Lieutenant Vance leaned over the glowing phosphor scope as the sonar ping returned a hollow bronze toll."
        sequel_prose = "Down in the wardroom twenty minutes later, his hands still shook around the chipped porcelain mug."
        patched = client.patch(
            f"/api/vault/sections/{s1['id']}",
            headers=headers,
            json={
                "patch": {
                    "chapter_title": "Chapter 1: Contact",
                    "prose": action_prose,
                    "swain": {
                        "goal": "Classify the deep thermal contact before the Soviet trawler closes.",
                        "conflict": "Bearing drifts directly under the destroyer keel.",
                        "disaster": "Every hydrophone goes dead on the seventh chime.",
                        "emotion": "Cold dread replacing routine watch fatigue.",
                        "thought": "No submarine hull rings like cast bronze.",
                        "decision": "Pull the classified 1931 polar chart from the captain's safe.",
                        "sequel_prose": sequel_prose,
                        "chapter_break_before_sequel": True,
                        "sequel_chapter_title": "Chapter 2: The Quiet After",
                        "no_sequel": False,
                    },
                }
            },
        ).json()["section"]
        expected_words = len(action_prose.split()) + len(sequel_prose.split())
        assert patched["word_count"] == expected_words

        # Scene 2: Fast-cut scene with no_sequel=True must omit sequel_prose from reader export.
        s2 = client.post(
            f"/api/vault/works/{wid}/sections",
            headers=headers,
            json={"title": "All Ahead Flank", "act_title": "Act III — Climax"},
        ).json()["section"]
        client.patch(
            f"/api/vault/sections/{s2['id']}",
            headers=headers,
            json={
                "patch": {
                    "chapter_title": "Chapter 3: Surface",
                    "prose": "The bridge telegraph clanged full ahead and the bow sliced into sleet.",
                    "swain": {
                        "no_sequel": True,
                        "sequel_prose": "SHOULD_NOT_EXPORT_WHEN_NO_SEQUEL",
                    },
                }
            },
        )

        bundle = client.get(f"/api/vault/works/{wid}").json()["bundle"]
        chapters = _build_reader_chapters(bundle["sections"])
        assert [c["title"] for c in chapters] == [
            "Chapter 1: Contact",
            "Chapter 2: The Quiet After",
            "Chapter 3: Surface",
        ]
        assert "hollow bronze toll" in chapters[0]["markdown"]
        assert "chipped porcelain mug" not in chapters[0]["markdown"]
        assert "chipped porcelain mug" in chapters[1]["markdown"]
        assert "SHOULD_NOT_EXPORT_WHEN_NO_SEQUEL" not in chapters[2]["markdown"]


def test_research_binder_recall_anachronism_and_multidraft_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, headers, host):
        created = client.post(
            "/api/vault/works",
            headers=headers,
            json={"title": "Hyperborea 1970", "doc_type": "short_story"},
        ).json()["bundle"]
        wid = created["work"]["id"]
        world_id = created["world"]["id"]

        # Add a Clark Ashton Smith literary quote AND a 1983 GPS real-fact to the Research Binder.
        q = client.post(
            f"/api/vault/worlds/{world_id}/entries",
            headers=headers,
            json={
                "truth_mode": "real_fact",
                "entry_type": "quote",
                "name": "Clark Ashton Smith",
                "timeline_date": "1931",
                "summary": "Beyond the pale of boreal ice lies Commoriom, white and silent.",
                "sources": ["The Tale of Satampra Zeiros (1931)"],
            },
        )
        assert q.status_code == 200
        assert q.json()["entry"]["entry_type"] == "quote"

        gps = client.post(
            f"/api/vault/worlds/{world_id}/entries",
            headers=headers,
            json={
                "truth_mode": "real_fact",
                "entry_type": "historical",
                "name": "GPS Satellite Navigation",
                "timeline_date": "1983",
                "summary": "GPS was not opened for civilian or routine naval bridge use until after 1983.",
                "sources": ["US Navy Navigation Archive"],
            },
        )
        assert gps.status_code == 200

        # Create a 1970 scene mentioning Clark Ashton Smith and GPS Satellite Navigation.
        s1 = client.post(
            f"/api/vault/works/{wid}/sections",
            headers=headers,
            json={"title": "CIC Plot", "act_title": "Act I — Setup"},
        ).json()["section"]
        client.patch(
            f"/api/vault/sections/{s1['id']}",
            headers=headers,
            json={
                "patch": {
                    "timeline_date": "1970-10-14",
                    "prose": "Vance checked GPS Satellite Navigation while reciting Clark Ashton Smith under his breath.",
                }
            },
        )

        # Verify Story Coach prompt receives BOTH the Research Binder quote AND the live 1970/1983 anachronism warning.
        bundle = host.vault.get_work_bundle(wid)
        assert any("GPS Satellite Navigation" in d["message"] for d in bundle["diagnostics"])
        prompt = build_story_coach_prompt(
            bundle,
            "Check Clark Ashton Smith quote accuracy and any historical errors in CIC Plot.",
            active_section_id=s1["id"],
        )
        assert "Commoriom" in prompt
        assert "GPS Satellite Navigation" in prompt

        # Advance through Draft 1 -> Loop back to Outlining (Draft 2) and verify auto-frozen Draft 1 archive.
        client.patch(
            f"/api/vault/works/{wid}",
            headers=headers,
            json={"patch": {"writing_mode": "pantser", "phase": "drafting"}},
        )
        looped = client.post(
            f"/api/vault/works/{wid}/drafts/next",
            headers=headers,
            json={"return_to": "planning", "note": "Tighten Act II pacing"},
        )
        assert looped.status_code == 200
        out = looped.json()["bundle"]
        assert out["work"]["draft_number"] == 2
        assert out["work"]["phase"] == "planning"
        assert any("draft 1" in str(m.get("name", "")).lower() for m in out["milestones"])


def test_codex_v22_ui_surface_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, _, _):
        html = client.get("/").text
        for expected_id in (
            'id="obModePlotter"',
            'id="obModePantser"',
            'id="btnObPantserGo"',
            'id="planWordsPerScene"',
            'id="btnSeedSlots"',
            'id="planActBudgets"',
            'id="swNoSequel"',
            'id="swCausalBanner"',
            'id="secSequelProse"',
            'id="entityLinksBar"',
            'id="btnRevModeOutline"',
            'id="btnRevModeRead"',
            'id="btnLoopDrafting"',
            'id="edChapterList"',
            'id="btnSaveChapters"',
            'id="btnCoachResearch"',
            'id="secPov"',
            'id="povCharList"',
            'id="btnPlanModeDoc"',
            'id="btnPlanModeSingle"',
            'id="btnDraftModeDoc"',
            'id="btnDraftModeSingle"',
            'id="planBeforeCards"',
            'id="planAfterCards"',
            'id="draftBeforeScenes"',
            'id="draftAfterScenes"',
            'id="secChapBreakBeforeSeq"',
            "Scene &amp; Sequel Card",
            "autoGrowAll",
            "openSceneCardModal",
            "povBreakHtml",
        ):
            assert expected_id in html, f"missing v2.2/v2.3 UI control: {expected_id}"
        # Premature Stage 2 Chapter input & internal jargon must be gone.
        assert 'id="swChap"' not in html
        assert "Unified Swain" not in html


def test_review_regressions_swain_merge_cliffhanger_order_nosequel_and_act_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _shell_client(tmp_path, monkeypatch) as (client, headers, host):
        created = client.post(
            "/api/vault/works",
            headers=headers,
            json={"title": "Regression Proof", "doc_type": "short_story"},
        ).json()["bundle"]
        wid, world_id = created["work"]["id"], created["world"]["id"]

        # 1. Proportional Act-% seeding (three_act 25/50/25 -> 8 slots = 2, 4, 2; equal 4x25% -> 6 slots = 2, 2, 1, 1)
        from sov_shell.lifecycle import OUTLINE_STYLES, _allocate_act_slots, _style_acts

        rom_slots = _allocate_act_slots(_style_acts(OUTLINE_STYLES["romancing_the_beat"]), 6)
        rom_counts: dict[str, int] = {}
        for act in rom_slots:
            rom_counts[act] = rom_counts.get(act, 0) + 1
        assert len(rom_counts) == 4 and sorted(rom_counts.values()) == [1, 1, 2, 2]

        seeded = client.post(
            f"/api/vault/works/{wid}/outline/apply",
            headers=headers,
            json={"style": "three_act", "target_slots": 8},
        ).json()["bundle"]["sections"]
        act_counts: dict[str, int] = {}
        for s in seeded:
            act_counts[s["act_title"]] = act_counts.get(s["act_title"], 0) + 1
        assert list(act_counts.values()) == [2, 4, 2]

        # 2. Combined word_count consistent on create & update, and respects no_sequel=True
        sec = host.vault.add_section(
            wid,
            title="Hydrophone",
            prose="One",
            swain={"sequel_prose": "two three four", "chapter_break_before_sequel": True},
        )
        assert sec["word_count"] == 4
        # Partial Swain backfill MUST merge (never wipe sequel_prose or chapter_break_before_sequel!)
        backfilled = host.vault.update_section(sec["id"], {"swain": {"goal": "Identify ping"}})
        assert backfilled["swain"]["sequel_prose"] == "two three four"
        assert backfilled["swain"]["chapter_break_before_sequel"] is True
        assert backfilled["word_count"] == 4
        # Disabling sequel drops sequel_prose from word_count too
        disabled = host.vault.update_section(sec["id"], {"swain": {"no_sequel": True}})
        assert disabled["word_count"] == 1
        host.vault.update_section(sec["id"], {"swain": {"no_sequel": False}})

        # 3. Cliffhanger split + subsequent untitled scene stays chronological (never reorders before sequel)
        sec2 = host.vault.add_section(wid, title="Later", prose="later scene prose")
        chapters = _build_reader_chapters([backfilled, sec2])
        assert [c["title"] for c in chapters] == ["Chapter 1", "Chapter 2"]
        assert "later scene prose" not in chapters[0]["markdown"]
        assert "two three four" in chapters[1]["markdown"]
        assert "later scene prose" in chapters[1]["markdown"]

        # 4. Research Binder anachronism diagnostic scans swain.sequel_prose too
        host.vault.add_world_entry(
            world_id,
            truth_mode="real_fact",
            entry_type="historical",
            name="GPS Satellite",
            timeline_date="1983",
            summary="Post-1983 navigation.",
        )
        host.vault.update_section(
            sec["id"],
            {
                "timeline_date": "1970-10-14",
                "prose": "Clean 1970 bridge watch.",
                "swain": {"sequel_prose": "Later he checked GPS Satellite in the wardroom."},
            },
        )
        diags = host.vault.get_work_bundle(wid)["diagnostics"]
        assert any("GPS Satellite" in d["message"] for d in diags)
