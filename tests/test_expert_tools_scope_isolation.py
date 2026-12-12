"""Vertical Slice 4 P0 tests: built-in expert.* tools unblocked with strict work/book/world scope isolation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sov_shell.host import MegaAppHost


def test_builtin_expert_tools_unblocked_and_strictly_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOV_SHELL_PACK_DIRS", raising=False)
    monkeypatch.delenv("SOV_SHELL_EXTRA_PACKS", raising=False)
    host = MegaAppHost(data_dir=tmp_path / "expert_scope_data")
    try:
        # Valid work:* and book:* scopes allow all 4 built-in expert.* tools.
        sid_a = host.session_for("work:book_a", lane="qwen-aule-local")
        sid_b = host.session_for("work:book_b", lane="qwen-aule-local")
        sid_book = host.session_for("book:42", lane="qwen-aule-local")

        r_skill = host.scoped_gateway.call_tool(
            "expert.load_skill",
            {"name": "codex-sage/story-craft"},
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_skill["ok"] is True and "body" in (r_skill.get("result") or {})

        r_add = host.scoped_gateway.call_tool(
            "expert.memory_add",
            {
                "key": "mara_trait",
                "content": "Mara cannot read; she recognizes the wax seal by touch.",
                "tags": "mara,canon",
            },
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_add["ok"] is True

        r_search_a = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara wax seal"},
            session_id=sid_a,
            lane="qwen-aule-local",
        )
        assert r_search_a["ok"] is True
        items_a = (r_search_a.get("result") or {}).get("items") or []
        assert any("cannot read" in str(it.get("content") or "") for it in items_a)

        # Cross-work isolation: Book B cannot read Book A's memory.
        r_search_b = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara wax seal"},
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert r_search_b["ok"] is True
        assert ((r_search_b.get("result") or {}).get("items") or []) == []

        r_hist = host.scoped_gateway.call_tool(
            "expert.session_history", {"limit": 5}, session_id=sid_a, lane="qwen-aule-local"
        )
        assert r_hist["ok"] is True

        # book:* scope works identically, including through JSON-RPC MCP tools/call.
        mcp_ok = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "expert.memory_add",
                        "arguments": {"key": "book42_note", "content": "Book 42 pacing note"},
                    },
                }
            ),
            session_id=sid_book,
            lane="qwen-aule-local",
        )
        assert mcp_ok is not None
        mcp_ok_obj = json.loads(mcp_ok)
        assert "error" not in mcp_ok_obj and "result" in mcp_ok_obj

        # Vault world:<world_hex> scopes also work for expert.* tools and stay isolated per world.
        sid_w1 = host.session_for("world:world_4f1acf0c", lane="qwen-aule-local")
        sid_w2 = host.session_for("world:world_9999aaaa", lane="qwen-aule-local")
        r_w_add = host.scoped_gateway.call_tool(
            "expert.memory_add",
            {"key": "world_lore", "content": "Iron bells ring twice before fogfall."},
            session_id=sid_w1,
            lane="qwen-aule-local",
        )
        assert r_w_add["ok"] is True
        r_w_search = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Iron bells fogfall"},
            session_id=sid_w1,
            lane="qwen-aule-local",
        )
        assert r_w_search["ok"] is True and any(
            "Iron bells" in str(it.get("content") or "")
            for it in ((r_w_search.get("result") or {}).get("items") or [])
        )
        r_w_other = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Iron bells fogfall"},
            session_id=sid_w2,
            lane="qwen-aule-local",
        )
        assert (
            r_w_other["ok"] is True and ((r_w_other.get("result") or {}).get("items") or []) == []
        )

        # Fail-closed checks: empty scope, cover:new, and mismatched explicit scope arg are DENIED_SCOPE.
        sid_empty = host.session_for("", lane="qwen-aule-local")
        for tool_name, args in (
            ("expert.load_skill", {"name": "codex-sage/story-craft"}),
            ("expert.memory_add", {"key": "k", "content": "v"}),
            ("expert.memory_search", {"query": "Mara"}),
            ("expert.session_history", {"limit": 5}),
        ):
            denied = host.scoped_gateway.call_tool(
                tool_name, args, session_id=sid_empty, lane="qwen-aule-local"
            )
            assert denied["ok"] is False and denied["status"] == "DENIED_SCOPE"

        sid_new = host.session_for("cover:new", lane="qwen-aule-local")
        denied_new = host.scoped_gateway.call_tool(
            "expert.memory_search", {"query": "Mara"}, session_id=sid_new, lane="qwen-aule-local"
        )
        assert denied_new["ok"] is False and denied_new["status"] == "DENIED_SCOPE"

        denied_mismatch = host.scoped_gateway.call_tool(
            "expert.memory_search",
            {"query": "Mara", "scope": "work:book_a"},
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert denied_mismatch["ok"] is False and denied_mismatch["status"] == "DENIED_SCOPE"

        mcp_denied = host.scoped_gateway.handle_mcp_request(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "expert.memory_search",
                        "arguments": {"query": "Mara", "scope": "work:book_a"},
                    },
                }
            ),
            session_id=sid_b,
            lane="qwen-aule-local",
        )
        assert mcp_denied is not None
        assert json.loads(mcp_denied)["error"]["code"] == -32602
    finally:
        host.close()
