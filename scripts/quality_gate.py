"""AST statement & anti-gaming quality gate for sov-shell (thin shell budget)."""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _stmt_count(node: ast.AST) -> int:
    return sum(
        1 for n in ast.walk(node) if isinstance(n, ast.stmt) and not isinstance(n, ast.Expr)
    ) + sum(
        1
        for n in ast.walk(node)
        if isinstance(n, ast.Expr) and not isinstance(n.value, ast.Constant)
    )


def main() -> int:
    cfg = tomllib.loads((ROOT / "sov_budget.toml").read_text(encoding="utf-8"))
    cap = int(cfg["base_statements"]) + int(cfg["per_capability_statements"]) * len(
        cfg.get("capabilities", [])
    )
    max_file = int(cfg["max_file_statements"])
    max_func = int(cfg["max_func_statements"])

    total = 0
    errors: list[str] = []
    for path in sorted((ROOT / "sov_shell").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        f_stmts = _stmt_count(tree)
        total += f_stmts
        print(f"{rel:35s} {f_stmts:5d} stmts")
        if f_stmts > max_file:
            errors.append(f"{rel}: {f_stmts} stmts > {max_file}")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                n_stmts = _stmt_count(node)
                if n_stmts > max_func:
                    errors.append(f"{rel}:{node.name}: {n_stmts} stmts > {max_func}")
    print(f"TOTAL: {total} / {cap} stmts")
    if total > cap:
        errors.append(f"Total statements {total} > cap {cap}")
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("QUALITY GATE PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
