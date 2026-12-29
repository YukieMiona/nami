#!/usr/bin/env python3
"""Control runs: remove one guard at a time, and prove that the named assertions fail.

    python tests/controls.py                 # the controls of tests/controls.toml
    python tests/controls.py FILE -j 2       # another list, 2 runs at the same time

A branch `try/**` carries the list, and `.github/workflows/controls.yml` runs it. Do not put a list on `main`. One entry:

    [[control]]
    name = "a row has 16 cells at most"
    suite = "test_suite_world_time"          # a name of tests/manifest.py, or the path of a Node test (*.test.mjs)
    file = "app/world_body_tool.py"
    old = '''count > 16'''                   # must be in the file one time
    new = '''False'''
    fails = ["b6_build_too_many"]            # each assertion that fails, with no detail; for Node, each test

In place of `file`, `old` and `new`, an entry can have `patch`: the text of a `git diff`, for example the way back to the
code before a change.

Each control runs in its own copy of the tree. The suite must pass on the unchanged copy first. A control is caught when
the assertions of `fails` fail, and no other one. Exit code 0: each control is caught. Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPLACEMENT = {"name", "suite", "fails", "file", "old", "new"}
PATCH = {"name", "suite", "fails", "patch"}
# `run_all.py -k` also takes a suite whose name only contains the text.
ONE_SUITE = ("import sys; from tests import run_all as r; r.SUITES = [s for s in r.SUITES if s['name'] == sys.argv[1]]; "
             "sys.exit(r.main(['-j', '1']))")


def read(path: Path) -> list[dict]:
    """Give the controls of a list. Raise ValueError for a list that cannot prove anything."""
    controls = tomllib.loads(path.read_text(encoding="utf-8")).get("control") or []
    if not controls:
        raise ValueError("the list has no [[control]]")
    for number, control in enumerate(controls, 1):
        if set(control) not in (REPLACEMENT, PATCH):
            raise ValueError(f"control {number} needs the keys {sorted(REPLACEMENT)} or {sorted(PATCH)}, "
                             f"and has {sorted(control)}")
        if not control["fails"] or not isinstance(control["fails"], list):
            raise ValueError(f"control {number} needs a list of names in `fails`")
    return controls


def change(tree: Path, control: dict) -> str:
    """Remove the guard in a copy of the tree. Give the reason when that is not possible."""
    if "patch" in control:
        done = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=tree, input=control["patch"], text=True,
                              capture_output=True, encoding="utf-8",
                              env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent)})
        return f"the patch does not apply: {done.stderr.strip()}" if done.returncode else ""
    path = tree / control["file"]
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if (count := text.count(control["old"])) != 1:
        return f"the change does not apply: `old` is {count} times in {control['file']}"
    path.write_text(text.replace(control["old"], control["new"]), encoding="utf-8")
    return ""


def run(tree: Path, suite: str) -> tuple[int | str, list[str], str]:
    """Run one suite in a tree. Give the exit code, the assertions that failed, and the output."""
    folder, command, limit = tree, [sys.executable, "-c", ONE_SUITE, suite], None  # The runner has its own time limit.
    if suite.endswith(".mjs"):
        folder = next((p for p in (tree / suite).parents if (p / "package.json").is_file()), tree)
        (folder / "node_modules").symlink_to(ROOT / folder.relative_to(tree) / "node_modules")
        suite = os.path.relpath(tree / suite, folder)
        command = ["node", "--test", "--test-force-exit", "--test-reporter=tap", suite]
        limit = int(os.environ.get("TEST_RUNNER_TIMEOUT", "300"))
    try:
        done = subprocess.run(command, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=limit,
                              env={**os.environ, "BOT_ROOT": str(tree)})
        code, raw = done.returncode, done.stdout
    except subprocess.TimeoutExpired as late:
        code, raw = "timeout", late.stdout or b""
    out = raw.decode("utf-8", errors="replace")
    if command[0] == "node":
        names = [re.sub(r"\\(.)", r"\1", n) for n in re.findall(r"^ *not ok \d+ - (.*?)(?: # .*)?$", out, re.M)]
        return code, [n for n in names if n != suite], out  # A file that crashes has a line with its own path.
    report = out.partition("FAILED SUITES DIRECT REPORT:")[2]
    return code, re.findall(r"^    \[FAIL\] (.*)$", report, re.M), out


def attempt(control: dict) -> tuple[int | str, list[str], str, str]:
    """Run the suite of one control in a fresh copy: `run`, and the reason when the change does not apply."""
    with tempfile.TemporaryDirectory(prefix="control-") as tmp:
        tree = Path(tmp) / "tree"
        shutil.copytree(ROOT, tree, symlinks=True, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
        why = change(tree, control) if "fails" in control else ""
        return ("not run", [], "", why) if why else (*run(tree, control["suite"]), "")


def judge(code: int | str, failed: list[str], fails: list[str]) -> str:
    """Give the reason why a control is not caught, or an empty text."""
    if code == 0:
        return "nothing failed: no test catches this"
    if not failed:
        return "it stopped with no name of an assertion"

    def covers(name: str, item: str) -> bool:
        return item == name or item.startswith(name + ": ")

    missing = [n for n in fails if not any(covers(n, item) for item in failed)]
    others = [item for item in failed if not any(covers(n, item) for n in fails)]
    return "; ".join([f"did not fail: {n}" for n in missing] + [f"another assertion failed: {item}" for item in others])


def show(out: str) -> None:
    for line in out.rstrip().splitlines()[-40:]:
        print("    | " + line[:300])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove one guard at a time, and prove that the named assertions fail.")
    parser.add_argument("list", nargs="?", type=Path, default=ROOT / "tests" / "controls.toml")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1, help="runs at the same time")
    args = parser.parse_args(argv)
    try:
        controls = read(args.list)
    except (OSError, ValueError) as problem:  # tomllib.TOMLDecodeError is a ValueError.
        print(f"RED     {args.list.name}: {problem}")
        return 1
    red = 0
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        suites = list(dict.fromkeys(c["suite"] for c in controls))
        sound = set()
        for suite, (code, _, out, _) in zip(suites, pool.map(attempt, [{"suite": s} for s in suites]), strict=True):
            print(f"{'ok' if code == 0 else 'RED':<7} unchanged code: {suite} exit={code}", flush=True)
            if code == 0:
                sound.add(suite)
            else:
                show(out)
        ready = [c for c in controls if c["suite"] in sound]
        for control in controls:
            if control not in ready:
                red += 1
                print(f"RED     {control['name']}: not run, because {control['suite']} does not pass on the unchanged code")
        for control, (code, failed, out, why) in zip(ready, pool.map(attempt, ready), strict=True):
            why = why or judge(code, failed, control["fails"])
            print(f"{'RED' if why else 'caught':<7} {control['name']}: {control['suite']} exit={code}, "
                  f"{why or 'failed: ' + ', '.join(control['fails'])}", flush=True)
            if why:
                red += 1
                show(out)
    print(f"CONTROLS caught={len(controls) - red} red={red}")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
