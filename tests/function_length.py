#!/usr/bin/env python3
"""The length limit of a function in the test suites: 200 lines or less.

A test function of 900 lines has many scenarios, and its first failure hides the checks
after it. Each function in `tests/suites/test_*.py` (a test, a helper, a nested function)
counts from its `def` line to its last line, as the syntax tree gives them. The decorators
do not count.

    python tests/function_length.py              # the long functions; exit code 1 if there is one
    python tests/function_length.py --root DIR   # the suites of a different folder

Standard library only. `tests/suites/test_suite_ops.py` runs `check()` on `tests/suites`.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

MAX_LINES = 200
SUITES = Path(__file__).resolve().parent / "suites"


def check(root: Path = SUITES, limit: int = MAX_LINES) -> list[str]:
    """Give one line for each function in `root/test_*.py` that has more than `limit` lines."""
    problems: list[str] = []
    for path in sorted(root.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            lines = (node.end_lineno or node.lineno) - node.lineno + 1
            if lines > limit:
                problems.append(f"{path.name}:{node.lineno} {node.name} has {lines} lines (limit {limit})")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=SUITES)
    args = parser.parse_args(argv)
    problems = check(args.root)
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
