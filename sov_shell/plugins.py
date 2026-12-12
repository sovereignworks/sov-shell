"""Declarative SOV App manifest, [widget] AppBridge rules, & fail-closed ScopeRegistry."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sov_expert.check_pack import read_pack_manifest_strict
from sov_expert.pack import BUILTIN_TOOL_NAMES, ExpertPack, load_pack

_VALUE_FORMATS: dict[str, re.Pattern[str]] = {
    "int_id": re.compile(r"^[1-9][0-9]{0,9}$"),
    "slug": re.compile(r"^[a-zA-Z0-9_-]{1,48}$"),
    "program_code": re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,23}$"),
    "cover_id": re.compile(r"^cov_[a-f0-9]{10}$"),
}
_SCOPE_VALUE_FORMATS: dict[str, re.Pattern[str]] = {
    **_VALUE_FORMATS,
    # StateStore.normalize_scope() lowercases persisted session scopes (e.g. program:CODEX -> program:codex).
    "program_code": re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,23}$"),
}
_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}:$")
_TOOL_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}\.$")
_ARG_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,23}\.[a-z][a-z0-9_]{1,47}$")
_BOOK_OR_RELEASE_TOOLS = frozenset({"publish.compile_interior", "publish.compile_epub"})


def _is_clean_label(val: Any) -> bool:
    if not isinstance(val, str) or not val or val != val.strip() or len(val) > 48:
        return False
    return all(
        unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp") for ch in val
    )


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


_CODEX_WORLD_TOOLS = frozenset(
    {
        "codex.create_series",
        "codex.list_world_entries",
        "codex.upsert_world_entry",
        "codex.promote_world_entry",
    }
)
_CODEX_WORLD_RULE = ScopeRule("codex.", "world:", "world_id", "int_id")

_BUILTIN_RULES: tuple[ScopeRule, ...] = (
    ScopeRule(
        "codex.",
        "book:",
        "story_id",
        "int_id",
        frozenset({"codex.list_stories", "codex.list_worlds", "codex.create_world"}),
    ),
    ScopeRule("vault.", "work:", "work_id", "slug"),
    ScopeRule(
        "cover.",
        "cover:",
        "project_id",
        "cover_id",
        frozenset({"cover.list_projects", "cover.inspect_geometry"}),
    ),
    ScopeRule("publish.", "release:", "release_id", "slug"),
)


def _rule_prefixes(rule: ScopeRule) -> tuple[str, str]:
    ns = rule.tool_prefix[:-1]
    return (f"{ns}:{rule.prefix}", rule.prefix)


class ScopeRegistry:
    """Fail-closed work-product scope validator for built-in and drop-in SOV App packs."""

    def __init__(self, extra_rules: Sequence[ScopeRule] = ()) -> None:
        self._rules: list[ScopeRule] = list(_BUILTIN_RULES)
        seen_t = {r.tool_prefix for r in self._rules}
        for rule in extra_rules:
            if rule.tool_prefix in seen_t:
                raise ValueError(f"Duplicate scope binding: {rule.tool_prefix}/{rule.prefix}")
            seen_t.add(rule.tool_prefix)
            self._rules.append(rule)
        self._scopeless: frozenset[str] = frozenset(
            t for r in self._rules for t in r.scopeless_tools
        )

    def is_scopeless(self, tool_name: str) -> bool:
        return tool_name in self._scopeless

    def validate_scope_syntax(self, scope: str) -> None:
        if scope in ("", "cover:new"):
            return
        matched_prefix = False
        for rule in (
            *self._rules,
            _CODEX_WORLD_RULE,
            ScopeRule("vault.", "world:", "world_id", "slug"),
        ):
            for pref in _rule_prefixes(rule):
                if scope.startswith(pref):
                    matched_prefix = True
                    val = scope[len(pref) :]
                    if _SCOPE_VALUE_FORMATS[rule.value_format].fullmatch(val):
                        return
        if matched_prefix:
            raise ValueError(f"Invalid scope value: {scope!r}")
        raise ValueError(f"Invalid work-product scope: {scope!r}")

    def _validate_single_rule(
        self, rule: ScopeRule, tool_name: str, args: dict[str, Any], scope: str
    ) -> None:
        if rule.arg_key not in args:
            raise ValueError(f"{tool_name} missing required scope arg {rule.arg_key!r}")
        val = args[rule.arg_key]
        ok_type = (type(val) is int) if rule.value_format == "int_id" else isinstance(val, str)
        if not ok_type or not _VALUE_FORMATS[rule.value_format].fullmatch(str(val)):
            raise ValueError(f"{tool_name} invalid {rule.arg_key!r} for {rule.value_format!r}")
        candidates = tuple(f"{p}{val}" for p in _rule_prefixes(rule))
        matched = (
            any(scope.lower() == c.lower() for c in candidates)
            if rule.value_format == "program_code"
            else scope in candidates
        )
        if not matched:
            raise ValueError(
                f"{tool_name} requires matching {rule.prefix}<{rule.arg_key}> (or {rule.tool_prefix[:-1]}:{rule.prefix}<{rule.arg_key}>) scope"
            )

    def _validate_rule_match(self, tool_name: str, args: dict[str, Any], scope: str) -> None:
        if tool_name in _CODEX_WORLD_TOOLS:
            self._validate_single_rule(_CODEX_WORLD_RULE, tool_name, args, scope)
            return
        for rule in self._rules:
            if tool_name.startswith(rule.tool_prefix):
                self._validate_single_rule(rule, tool_name, args, scope)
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
        if tool_name in BUILTIN_TOOL_NAMES:
            if (arg_sc := args.get("scope")) is not None and str(
                arg_sc
            ).strip().lower() != scope.lower():
                raise ValueError(f"{tool_name} scope mismatch: {arg_sc!r} != {scope!r}")
            return
        if tool_name in _BOOK_OR_RELEASE_TOOLS:
            if not scope.startswith(("book:", "release:")):
                raise ValueError(f"{tool_name} requires book:* or release:* scope")
            return
        self._validate_rule_match(tool_name, args, scope)


def _read_pack_manifest_strict(pack_root: Path) -> dict[str, Any]:
    """Read sov-app.toml strictly inside the hashed pack root (returns {} only if absent)."""
    cand = pack_root.resolve() / "sov-app.toml"
    if not cand.exists() and not cand.is_symlink():
        return {}
    data, _ = read_pack_manifest_strict(pack_root)
    return data


def _parse_scopeless_tools(
    raw_sl: Any, t_pref: str, pack: ExpertPack, pack_tools: set[str]
) -> frozenset[str]:
    if not isinstance(raw_sl, list) or not all(
        isinstance(x, str) and x.startswith(t_pref) and _TOOL_NAME_RE.fullmatch(x) for x in raw_sl
    ):
        raise ValueError("Invalid [scope].scopeless_tools list")
    sl_set = frozenset(raw_sl)
    if not sl_set.issubset(pack_tools):
        raise ValueError("scopeless_tools must be a subset of tools declared by the pack")
    for tname in sl_set:
        if pack.policy.rules.get(tname) != "allow":
            raise ValueError(f"scopeless tool {tname!r} must have 'allow' policy")
    return sl_set


def _parse_scope_rule(raw_scope: Any, pack: ExpertPack, pack_tools: set[str]) -> ScopeRule | None:
    if raw_scope is None:
        return None
    if not isinstance(raw_scope, dict):
        raise ValueError("[scope] must be a TOML table")
    t_pref, pref, akey, vfmt = (
        str(raw_scope.get(k) or "") for k in ("tool_prefix", "prefix", "arg_key", "value_format")
    )
    if (
        not _TOOL_PREFIX_RE.fullmatch(t_pref)
        or not _PREFIX_RE.fullmatch(pref)
        or not _ARG_KEY_RE.fullmatch(akey)
        or vfmt not in _VALUE_FORMATS
    ):
        raise ValueError(f"Invalid [scope] rule: {t_pref!r}/{pref!r}/{akey!r}/{vfmt!r}")
    sl_set = _parse_scopeless_tools(
        raw_scope.get("scopeless_tools") or [], t_pref, pack, pack_tools
    )
    if any(not t.startswith(t_pref) for t in pack_tools):
        raise ValueError(f"All pack tools must match [scope].tool_prefix {t_pref!r}")
    return ScopeRule(t_pref, pref, akey, vfmt, sl_set)


def _parse_one_quick_action(
    act: Any,
    allowed_set: set[str],
    pack: ExpertPack,
    uri: str,
    scopes: ScopeRegistry,
) -> dict[str, Any]:
    if not isinstance(act, dict):
        raise ValueError("quick_action must be a table")
    lbl, tname = act.get("label"), act.get("tool")
    scope = str(act.get("scope") or "")
    raw_args = act.get("args", {})
    if not _is_clean_label(lbl):
        raise ValueError(f"Invalid quick_action label: {lbl!r}")
    if not isinstance(tname, str) or tname not in allowed_set or tname not in pack.tools:
        raise ValueError(f"quick_action tool {tname!r} must be in widget.allowed_tools")
    if pack.policy.rules.get(tname) != "allow":
        raise ValueError(f"quick_action tool {tname!r} must have 'allow' policy")
    if not isinstance(raw_args, dict):
        raise ValueError("quick_action args must be a table")
    scopes.validate_call(tname, raw_args, scope)
    return {"label": lbl, "tool": tname, "scope": scope, "args": raw_args, "target_uri": uri}


def _parse_quick_actions(
    raw_actions: Any,
    allowed_set: set[str],
    pack: ExpertPack,
    uri: str,
    scopes: ScopeRegistry,
) -> list[dict[str, Any]]:
    if raw_actions is None:
        return []
    if not isinstance(raw_actions, list) or len(raw_actions) > 4:
        raise ValueError("[widget].quick_actions must be a list of <= 4 items")
    return [_parse_one_quick_action(act, allowed_set, pack, uri, scopes) for act in raw_actions]


def _parse_widget_spec(
    raw_widget: Any, pack: ExpertPack, scopes: ScopeRegistry
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if raw_widget is None:
        return None, []
    if not isinstance(raw_widget, dict):
        raise ValueError("[widget] must be a TOML table")
    uri = raw_widget.get("uri")
    if not isinstance(uri, str) or uri not in pack.ui_resources:
        raise ValueError(f"[widget].uri {uri!r} is not declared in pack ui_resources")
    raw_allowed = raw_widget.get("allowed_tools")
    allowed = [] if raw_allowed is None else raw_allowed
    if not isinstance(allowed, list) or not all(isinstance(x, str) for x in allowed):
        raise ValueError("[widget].allowed_tools must be a list of tool names")
    for tname in allowed:
        if (
            tname in BUILTIN_TOOL_NAMES
            or tname not in pack.tools
            or pack.policy.rules.get(tname) != "allow"
        ):
            raise ValueError(f"[widget].allowed_tools {tname!r} must be an 'allow' pack tool")
    default_scope = str(raw_widget.get("default_scope") or "")
    scopes.validate_scope_syntax(default_scope)
    actions = _parse_quick_actions(raw_widget.get("quick_actions"), set(allowed), pack, uri, scopes)
    return {"uri": uri, "allowed_tools": list(allowed), "default_scope": default_scope}, actions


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
) -> tuple[list[dict[str, Any]], ScopeRegistry, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Load per-pack metadata, contracts, [scope] rules, and declarative [widget] rules/actions."""
    loaded: list[tuple[ExpertPack, dict[str, Any]]] = []
    extra_rules: list[ScopeRule] = []
    for pdir in pack_dirs:
        p = load_pack(pdir)
        raw = _read_pack_manifest_strict(p.root)
        non_builtin = {n for n, spec in p.tools.items() if spec.server != "builtin"}
        rule = _parse_scope_rule(raw.get("scope"), p, non_builtin)
        if rule is not None:
            extra_rules.append(rule)
        loaded.append((p, raw))

    scopes = ScopeRegistry(extra_rules)
    manifests: list[dict[str, Any]] = []
    widget_rules: dict[str, dict[str, Any]] = {}
    quick_actions: list[dict[str, Any]] = []
    for p, raw in loaded:
        defaults = _BUILTIN_META.get(p.expert_id, {})
        raw_app = raw.get("app")
        app_sec: dict[str, Any] = raw_app if isinstance(raw_app, dict) else {}
        consumes, produces = _extract_contracts(raw, defaults)
        w_spec, w_acts = _parse_widget_spec(raw.get("widget"), p, scopes)
        if w_spec is not None:
            widget_rules[w_spec["uri"]] = w_spec
        quick_actions.extend(w_acts)
        manifests.append(
            {
                "expert_id": p.expert_id,
                "app_id": str(app_sec.get("id") or defaults.get("app_id") or p.expert_id),
                "name": str(app_sec.get("name") or defaults.get("name") or p.expert_id),
                "version": str(app_sec.get("version") or defaults.get("version") or "0.1.0"),
                "pack_sha256": p.pack_sha256[:16],
                "tools_count": len(p.tools),
                "tools": sorted(p.tools),
                "consumes": consumes,
                "produces": produces,
                "ui_resources": sorted(p.ui_resources),
            }
        )
    return manifests, scopes, widget_rules, quick_actions
