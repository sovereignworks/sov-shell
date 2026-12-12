"""CLI-first --json interface for SOV Mega-App Shell (every GUI button is a CLI command)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sov_shell.host import MegaAppHost


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sov-shell", description="SOV Mega-App Shell CLI (--json)")
    p.add_argument(
        "--data-dir",
        default=os.environ.get("SOV_SHELL_DATA_DIR") or "./shell_data",
        help="State dir",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, msg in (
        ("status", "Show composed packs, tools, ui:// resources, and pending approvals"),
        ("audit", "Tail append-only PolicyGateway audit log"),
        ("approvals", "List pending Tier-2 confirmation tickets"),
    ):
        sub.add_parser(name, help=msg)

    c_call = sub.add_parser("call", help="Execute a PolicyGateway tool call directly")
    for flag, kw in (
        ("tool", {"help": "Tool name (e.g. codex.export_book_brief)"}),
        ("--args", {"default": "{}", "help": "JSON arguments object"}),
        ("--scope", {"default": "", "help": "Work-product scope (book:1, cover:..., release:...)"}),
        ("--lane", {"default": "qwen-aule-local"}),
    ):
        c_call.add_argument(flag, **kw)

    c_prompt = sub.add_parser("prompt", help="Send a prompt via local Qwen ACP or shell router")
    for flag, kw in (
        ("message", {}),
        ("--scope", {"default": ""}),
        ("--lane", {"default": "qwen-aule-local"}),
    ):
        c_prompt.add_argument(flag, **kw)

    for act in ("approve", "reject"):
        c_dec = sub.add_parser(act, help=f"{act.capitalize()} a pending Tier-2 confirmation ticket")
        for flag, kw in (
            ("ticket_id", {}),
            ("--by", {"default": "mark"}),
            ("--note", {"default": ""}),
        ):
            c_dec.add_argument(flag, **kw)
    return p


def run_cli(
    argv: Sequence[str] | None = None, *, host: MegaAppHost | None = None
) -> dict[str, Any]:
    args, owned = _build_parser().parse_args(argv), host is None
    runtime = host or MegaAppHost(Path(args.data_dir))
    try:
        if args.cmd in ("status", "audit", "approvals"):
            return {
                "status": runtime.status_snapshot,
                "audit": lambda: {"audit": runtime.state.tail_audit(limit=40)},
                "approvals": lambda: {"pending": runtime.list_confirmations(status="pending")},
            }[args.cmd]()
        if args.cmd == "call":
            parsed_args = json.loads(args.args)
            if not isinstance(parsed_args, dict):
                raise ValueError("--args must decode to a JSON object")
            return runtime.call_tool(args.tool, parsed_args, scope=args.scope, lane=args.lane)
        if args.cmd == "prompt":
            return runtime.handle_prompt(args.message, scope=args.scope, lane=args.lane)
        return runtime.decide_confirmation(
            args.ticket_id,
            decision="approved" if args.cmd == "approve" else "rejected",
            resolved_by=args.by,
            note=args.note,
        )
    finally:
        if owned:
            runtime.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        out = run_cli(argv)
        print(json.dumps(out, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
