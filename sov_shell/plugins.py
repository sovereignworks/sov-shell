"""Declarative SOV App manifest & fail-closed scope registry for mounted packs."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sov_expert.pack import ExpertPack, load_pack

_VALUE_FORMATS: dict[str, re.Pattern[str]] = {
    "int_id": re.compile(r"^[1-9][0-9]{0,9}$"),
    "slug": re.compile(r"^[a-zA-Z0-9_-]{1,48}$"),
    "program_code": re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,23}$"),
    "cover_id": re.compile(r"^cov_[a-f0-9]{10}$"),
}
_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}:$")
_TOOL_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}\.$")
_ARG_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,47}$")
_BOOK_OR_RELEASE_TOOLS = frozenset({"publish.compile_interior", "publish.compile_epub"})
_MAX_MANIFEST_BYTES = 64 * 1024

_BUILTIN_META: dict[str, dict[str, Any]] = {
    "codex-sage": {
        "app_id": "the-infinite-codex",
        "name": "The Infinite Codex",
        "version": "0.2.0",
        "consumes": [],
        "produces": ["sov.book.brief@1"],
    },
    "cover-studio": {
        "app_id": "sov-cover",
        "name": "Book Cover Studio",
        "version": "0.1.0",
        "consumes": ["sov.book.brief@1", "sov.artwork.asset@1"],
        "produces": ["sov.artwork.asset@1", "sov.cover.package@1"],
    },
    "publish-desk": {
        "app_id": "publishing",
        "name": "SovereignWorks Publishing",
        "version": "0.3.0",
        "consumes": ["sov.book.brief@1", "sov.cover.package@1"],
        "produces": ["sov.release.bundle@1"],
    },
}


@dataclass(frozen=True)
class ScopeRule:
    tool_prefix: str
    prefix: str
    arg_key: str
    value_format: str
    scopeless_tools: frozenset[str] = frozenset()


_BUILTIN_RULES: tuple[ScopeRule, ...] = (
    ScopeRule("codex.", "book:", "story_id", "int_id", frozenset({"codex.list_stories"})),
    ScopeRule(
        "cover.",
        "cover:",
        "project_id",
        "cover_id",
        frozenset({"cover.list_projects", "cover.inspect_geometry"}),
    ),
    ScopeRule("publish.", "release:", "release_id", "slug"),
)


class ScopeRegistry:
    """Fail-closed work-product scope validator for built-in and drop-in SOV App packs."""

    def __init__(self, extra_rules: Sequence[ScopeRule] = ()) -> None:
        self._rules: list[ScopeRule] = list(_BUILTIN_RULES)
        seen_t = {r.tool_prefix for r in self._rules}
        seen_p = {r.prefix for r in self._rules}
        for rule in extra_rules:
            if rule.tool_prefix in seen_t or rule.prefix in seen_p:
                raise ValueError(f"Duplicate scope binding: {rule.tool_prefix}/{rule.prefix}")
            seen_t.add(rule.tool_prefix)
            seen_p.add(rule.prefix)
            self._rules.append(rule)
        self._scopeless: frozenset[str] = frozenset(
            t for r in self._rules for t in r.scopeless_tools
        )

    def validate_scope_syntax(self, scope: str) -> None:
        if scope in ("", "cover:new"):
            return
        for rule in self._rules:
            if scope.startswith(rule.prefix):
                val = scope[len(rule.prefix) :]
                if _VALUE_FORMATS[rule.value_format].fullmatch(val):
                    return
                raise ValueError(f"Invalid scope value for {rule.prefix}: {scope!r}")
        raise ValueError(f"Invalid work-product scope: {scope!r}")

    def _validate_rule_match(self, tool_name: str, args: dict[str, Any], scope: str) -> None:
        for rule in self._rules:
            if tool_name.startswith(rule.tool_prefix):
                expected = f"{rule.prefix}{args.get(rule.arg_key)}"
                if not scope.startswith(rule.prefix) or expected != scope:
                    raise ValueError(
                        f"{tool_name} requires matching {rule.prefix}<{rule.arg_key}> scope"
                    )
                return
        raise ValueError(f"Tool {tool_name!r} has no scope binding")

    def validate_call(self, tool_name: str, args: dict[str, Any], scope: str) -> None:
        self.validate_scope_syntax(scope)
        if tool_name in self._scopeless:
            return
        if tool_name == "cover.create_project":
            if scope != "cover:new":
                raise ValueError("cover.create_project requires scope 'cover:new'")
            return
        if scope == "cover:new" or not scope:
            raise ValueError(
                f"Tool {tool_name!r} requires a bound work-product scope, got {scope!r}"
            )
        if tool_name in _BOOK_OR_RELEASE_TOOLS:
            if not scope.startswith(("book:", "release:")):
                raise ValueError(f"{tool_name} requires book:* or release:* scope")
            return
        self._validate_rule_match(tool_name, args, scope)


def _read_pack_manifest_strict(pack_root: Path) -> dict[str, Any]:
    """Read sov-app.toml strictly inside the hashed pack root using O_NOFOLLOW (fail closed on symlinks)."""
    cand = pack_root.resolve() / "sov-app.toml"
    if not cand.exists() and not cand.is_symlink():
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(cand), flags)
    except OSError as exc:
        raise ValueError(f"Cannot safely open pack manifest {cand.name}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("Pack manifest must be a bounded regular file")
        raw = os.read(fd, _MAX_MANIFEST_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError("Pack manifest exceeds max bytes")
    return tomllib.loads(raw.decode("utf-8"))


def _parse_scopeless_tools(raw_sl: Any, t_pref: str, pack_tools: set[str]) -> frozenset[str]:
    if not isinstance(raw_sl, list) or not all(
        isinstance(x, str) and x.startswith(t_pref) and _TOOL_NAME_RE.fullmatch(x) for x in raw_sl
    ):
        raise ValueError("Invalid [scope].scopeless_tools list")
    sl_set = frozenset(raw_sl)
    if not sl_set.issubset(pack_tools):
        raise ValueError("scopeless_tools must be a subset of tools declared by the pack")
    return sl_set


def _parse_scope_rule(raw_scope: Any, pack_tools: set[str]) -> ScopeRule | None:
    if raw_scope is None:
        return None
    if not isinstance(raw_scope, dict):
        raise ValueError("[scope] must be a TOML table")
    t_pref = str(raw_scope.get("tool_prefix") or "")
    pref = str(raw_scope.get("prefix") or "")
    akey = str(raw_scope.get("arg_key") or "")
    vfmt = str(raw_scope.get("value_format") or "")
    if not _TOOL_PREFIX_RE.fullmatch(t_pref) or not _PREFIX_RE.fullmatch(pref):
        raise ValueError(f"Invalid [scope] prefixes: {t_pref!r}, {pref!r}")
    if not _ARG_KEY_RE.fullmatch(akey) or vfmt not in _VALUE_FORMATS:
        raise ValueError(f"Invalid [scope] arg_key/value_format: {akey!r}, {vfmt!r}")
    sl_set = _parse_scopeless_tools(raw_scope.get("scopeless_tools") or [], t_pref, pack_tools)
    if any(not t.startswith(t_pref) for t in pack_tools):
        raise ValueError(f"All pack tools must match [scope].tool_prefix {t_pref!r}")
    return ScopeRule(t_pref, pref, akey, vfmt, sl_set)


def _extract_contracts(
    manifest: dict[str, Any], default: dict[str, Any]
) -> tuple[list[str], list[str]]:
    raw_c = manifest.get("contracts")
    if isinstance(raw_c, dict):
        return [str(x) for x in raw_c.get("consumes") or []], [
            str(x) for x in raw_c.get("produces") or []
        ]
    return list(default.get("consumes", [])), list(default.get("produces", []))


def load_pack_metadata(
    pack_dirs: Sequence[Path],
) -> tuple[list[dict[str, Any]], ScopeRegistry]:
    """Load per-pack metadata, contracts, and pack-confined [scope] rules pinned by pack_sha256."""
    manifests: list[dict[str, Any]] = []
    extra_rules: list[ScopeRule] = []
    for pdir in pack_dirs:
        p: ExpertPack = load_pack(pdir)
        raw = _read_pack_manifest_strict(p.root)
        defaults = _BUILTIN_META.get(p.expert_id, {})
        raw_app = raw.get("app")
        app_sec: dict[str, Any] = raw_app if isinstance(raw_app, dict) else {}
        consumes, produces = _extract_contracts(raw, defaults)
        non_builtin_tools = {n for n, spec in p.tools.items() if spec.server != "builtin"}
        rule = _parse_scope_rule(raw.get("scope"), non_builtin_tools)
        if rule is not None:
            extra_rules.append(rule)
        manifests.append(
            {
                "expert_id": p.expert_id,
                "app_id": str(app_sec.get("id") or defaults.get("app_id") or p.expert_id),
                "name": str(app_sec.get("name") or defaults.get("name") or p.expert_id),
                "version": str(app_sec.get("version") or defaults.get("version") or "0.1.0"),
                "pack_sha256": p.pack_sha256[:16],
                "tools_count": len(p.tools),
                "consumes": consumes,
                "produces": produces,
                "ui_resources": sorted(p.ui_resources),
            }
        )
    return manifests, ScopeRegistry(extra_rules)
