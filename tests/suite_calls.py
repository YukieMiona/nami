#!/usr/bin/env python3
"""Each `test_*` function of a suite must run (2026-11-29).

A suite runs only the test functions that its `main()` calls. A new `test_*` that no code of the
suite names passes in silence: its checks never run. This check gives each top-level `test_*`
function of `tests/suites/test_*.py` that no other line of the same file names (a call, or a name
in a list of tests).

    python tests/suite_calls.py              # the functions that do not run; exit code 1 if there is one
    python tests/suite_calls.py --root DIR   # the suites of a different folder

Standard library only. `tests/suites/test_suite_ops.py` runs `check()` on `tests/suites`.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

SUITES = Path(__file__).resolve().parent / "suites"


def check(root: Path = SUITES) -> list[str]:
    """Give one line for each top-level `test_*` function in `root/test_*.py` that its file never names."""
    problems: list[str] = []
    for path in sorted(root.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        named = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        for node in tree.body:
            is_test = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            if is_test and node.name not in named:
                problems.append(f"{path.name}:{node.lineno} {node.name} is not called: add it to main() of the suite")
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
