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
