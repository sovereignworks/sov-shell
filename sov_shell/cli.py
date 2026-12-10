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

    sub.add_parser(
        "status", help="Show composed packs, tools, ui:// resources, and pending approvals"
    )
    sub.add_parser("audit", help="Tail append-only PolicyGateway audit log")
    sub.add_parser("approvals", help="List pending Tier-2 confirmation tickets")

    c_call = sub.add_parser("call", help="Execute a PolicyGateway tool call directly")
    c_call.add_argument("tool", help="Tool name (e.g. codex.export_book_brief)")
    c_call.add_argument("--args", default="{}", help="JSON arguments object")
    c_call.add_argument(
        "--scope", default="", help="Work-product scope (book:1, cover:..., release:...)"
    )
    c_call.add_argument("--lane", default="qwen-aule-local")

    c_prompt = sub.add_parser("prompt", help="Send a prompt via local Qwen ACP or shell router")
    c_prompt.add_argument("message")
    c_prompt.add_argument("--scope", default="")
    c_prompt.add_argument("--lane", default="qwen-aule-local")

    for act in ("approve", "reject"):
        c_dec = sub.add_parser(act, help=f"{act.capitalize()} a pending Tier-2 confirmation ticket")
        c_dec.add_argument("ticket_id")
        c_dec.add_argument("--by", default="mark")
        c_dec.add_argument("--note", default="")
    return p


def run_cli(
    argv: Sequence[str] | None = None, *, host: MegaAppHost | None = None
) -> dict[str, Any]:
    args = _build_parser().parse_args(argv)
    owned = host is None
    runtime = host or MegaAppHost(Path(args.data_dir))
    try:
        if args.cmd == "status":
            return runtime.status_snapshot()
        if args.cmd == "audit":
            return {"audit": runtime.state.tail_audit(limit=40)}
        if args.cmd == "approvals":
            return {"pending": runtime.list_confirmations(status="pending")}
        if args.cmd == "call":
            parsed_args = json.loads(args.args)
            if not isinstance(parsed_args, dict):
                raise ValueError("--args must decode to a JSON object")
            return runtime.call_tool(args.tool, parsed_args, scope=args.scope, lane=args.lane)
        if args.cmd == "prompt":
            return runtime.handle_prompt(args.message, scope=args.scope, lane=args.lane)
        decision = "approved" if args.cmd == "approve" else "rejected"
        return runtime.decide_confirmation(
            args.ticket_id, decision=decision, resolved_by=args.by, note=args.note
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
