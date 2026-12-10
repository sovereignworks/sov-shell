"""Tests for env-configured TrustedHostMiddleware allowed_hosts & strict compile_article scope."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sov_shell.plugins import ScopeRegistry
from sov_shell.web import _resolve_allowed_hosts, create_app


def test_allowed_hosts_env_and_wildcard_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOV_SHELL_ALLOWED_HOSTS", "sov-factory.tailf35294.ts.net, testserver")
    app = create_app(tmp_path / "shell")
    client = TestClient(app, base_url="http://sov-factory.tailf35294.ts.net")
    assert client.get("/health").status_code == 200

    bad = TestClient(app, base_url="http://evil.example.com")
    assert bad.get("/health").status_code == 400

    # Explicit allowed_hosts is not widened by environment variable
    assert _resolve_allowed_hosts(["127.0.0.1"]) == ["127.0.0.1"]
    assert _resolve_allowed_hosts([]) == []

    assert _resolve_allowed_hosts(["LocalHost"]) == ["localhost"]

    monkeypatch.setenv("SOV_SHELL_ALLOWED_HOSTS", "*.ts.net")
    with pytest.raises(ValueError, match="Wildcards and ports"):
        _resolve_allowed_hosts(None)

    monkeypatch.setenv("SOV_SHELL_ALLOWED_HOSTS", "sov-factory.tailf35294.ts.net:8443")
    with pytest.raises(ValueError, match="Wildcards and ports"):
        _resolve_allowed_hosts(None)


def test_compile_article_strict_release_scope() -> None:
    reg = ScopeRegistry()
    reg.validate_call(
        "publish.compile_article", {"markdown": "# Hi", "release_id": "rel-1"}, "release:rel-1"
    )
    with pytest.raises(ValueError, match="matching release:"):
        reg.validate_call(
            "publish.compile_article", {"markdown": "# Hi", "release_id": "rel-2"}, "release:rel-1"
        )
    with pytest.raises(ValueError, match="missing required scope arg"):
        reg.validate_call("publish.compile_article", {"markdown": "# Hi"}, "release:rel-1")
    with pytest.raises(ValueError, match="matching release:"):
        reg.validate_call(
            "publish.compile_article", {"markdown": "# Hi", "release_id": "rel-1"}, "book:1"
        )
