#!/usr/bin/env python3
"""Run the controls in tests/controls.toml (see tests/README.md, Control runs).

Each suite runs on the unchanged code first. Each control then gets a fresh copy.
Only a completed run with exactly the listed failures counts as caught.
"""

from __future__ import annotations

import argparse
import json
import os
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


def read(path: Path) -> list[dict]:
    """Validate the whole list before starting any worker."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    controls = data.get("control")
    if set(data) != {"control"} or not isinstance(controls, list) or not controls:
        raise ValueError(f"expected only [[control]] entries, got {sorted(data)}")
    for number, item in enumerate(controls, 1):
        if not isinstance(item, dict):
            raise ValueError(f"control {number} is not a table")
        label = f"control {number} ({item.get('name')!r})"
        if set(item) not in (REPLACEMENT, PATCH):
            raise ValueError(f"{label}: expected name, suite, fails and either patch or file, old, new")
        fails = item["fails"]
        if not isinstance(fails, list) or not fails:
            raise ValueError(f"{label}: fails needs a list of names")
        for value in [*(v for k, v in item.items() if k != "fails" and (k != "new" or v != "")), *fails]:
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError(f"{label}: each value must be nonempty text")
        if len(set(fails)) != len(fails):
            raise ValueError(f"{label}: duplicate assertion name")
        if "old" in item and item["old"] == item["new"]:
            raise ValueError(f"{label}: replacement changes nothing")
    return controls


def inside(tree: Path, name: str) -> Path:
    path = (tree / name).resolve()
    if not path.is_relative_to(tree):
        raise ValueError(f"outside the copy: {name}")
    return path


def change(tree: Path, item: dict) -> None:
    if "patch" in item:
        # A hunk can replace a line with itself. Compare the resulting files.
        done = subprocess.run(["git", "apply", "--apply", "--numstat", "-z", "--whitespace=nowarn", "-"],
                              cwd=tree, input=item["patch"], capture_output=True, encoding="utf-8",
                              env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent)})
        if done.returncode:
            raise ValueError(f"the patch does not apply: {done.stderr.strip()}")
        for line in done.stdout.split("\0"):
            if line:
                name = line.split("\t", 2)[2]
                before, after = inside(ROOT, name), inside(tree, name)
                if not before.exists() or not after.exists() or before.read_bytes() != after.read_bytes():
                    return
        raise ValueError("the patch changes nothing")
    path = inside(tree, item["file"])
    text = path.read_text(encoding="utf-8")
    if (count := text.count(item["old"])) != 1:
        raise ValueError(f"`old` is {count} times in {item['file']}")
    path.write_text(text.replace(item["old"], item["new"]), encoding="utf-8")


def run(tree: Path, suite: str) -> tuple[int, dict]:
    folder = tree
    command = [sys.executable, str(inside(tree, "tests/run_all.py")), "--control", suite]
    if suite.endswith(".mjs"):
        test = inside(tree, suite)
        if not test.name.endswith(".test.mjs") or not test.is_file() or any(c in suite for c in "*?[]{}"):
            raise ValueError("expected one .test.mjs file")
        folder = test.parent
        while folder != tree and not (folder / "package.json").exists():
            folder = folder.parent
        if not inside(tree, str(folder / "package.json")).is_file():
            raise ValueError("missing package.json")
        deps = inside(ROOT, str(folder.relative_to(tree) / "node_modules"))
        if deps.is_dir():
            shutil.copytree(deps, folder / "node_modules", symlinks=True)
        limit = int(os.environ.get("TEST_RUNNER_TIMEOUT", "300"))
        # With one file, a separate Node worker can hide a crash after a failed subtest.
        command = ["timeout", "-k", "5", str(min(limit, 300)), "node", "--test", "--test-timeout=60000",
                   "--experimental-test-isolation=none", "--test-force-exit",
                   f"--test-reporter={ROOT / 'tests/control_report.mjs'}", str(test)]
    done = subprocess.run(command, cwd=folder, capture_output=True,
                          env={**os.environ, "BOT_ROOT": str(tree)})
    if done.returncode == 124:
        raise ValueError("timeout")
    if done.returncode < 0:
        raise ValueError(f"signal {-done.returncode}")
    try:
        result = json.loads(done.stdout)
    except ValueError as exc:
        raise ValueError(f"crash: no result (exit={done.returncode}): {done.stderr[-500:]!r}") from exc
    return done.returncode, result


def attempt(item: dict, baseline: set[str] | None = None) -> tuple[str, set[str], set[str], str]:
    """Give the exit status, names run and failed, and any reason to reject the run."""
    code = "not run"
    try:
        with tempfile.TemporaryDirectory(prefix="control-") as tmp:
            tree = Path(tmp).resolve() / "tree"
            shutil.copytree(ROOT, tree, symlinks=True, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            if "fails" in item:
                change(tree, item)
            status, result = run(tree, item["suite"])
            code = str(status)
            if result["end"] != "normal":
                raise ValueError(result["end"])
            if result["skipped"]:
                raise ValueError(f"skipped: {result['skipped']}")
            ran, failed = set(result["ran"]), set(result["failed"])
            if not ran:
                raise ValueError("no checks ran")
            if status != int(bool(failed)) or not failed <= ran:
                raise ValueError("exit or names disagree with the result")
            if baseline and not result.get("first_failure") and (missing := baseline - ran):
                raise ValueError(f"incomplete: did not run {sorted(missing)}")
            return code, ran, failed, ""
    except (OSError, ValueError) as exc:
        return code, set(), set(), str(exc)


def judge(failed: set[str], expected: set[str]) -> str:
    if not failed:
        return "nothing failed: no test catches this"
    return "; ".join([f"did not fail: {n}" for n in sorted(expected - failed)] +
                     [f"another assertion failed: {n}" for n in sorted(failed - expected)])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("list", nargs="?", type=Path, default=ROOT / "tests" / "controls.toml")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args(argv)
    try:
        controls = read(args.list)
    except (OSError, ValueError) as problem:
        print(f"RED     {args.list.name}: {problem}")
        return 1
    red = 0
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        suites = list(dict.fromkeys(c["suite"] for c in controls))
        baseline = dict(zip(suites, pool.map(attempt, ({"suite": s} for s in suites)), strict=True))
        ready = []
        for item in controls:
            code, ran, failed, why = baseline[item["suite"]]
            missing = set(item["fails"]) - ran
            if why or failed or missing:
                reason = why or f"failed={sorted(failed)}, not run={sorted(missing)}"
                print(f"RED     {item['name']}: unchanged {item['suite']} exit={code}, {reason}", flush=True)
                red += 1
            else:
                ready.append(item)
        results = pool.map(attempt, ready, (baseline[c["suite"]][1] for c in ready))
        for item, (code, _, failed, why) in zip(ready, results, strict=True):
            why = why or judge(failed, set(item["fails"]))
            print(f"{'RED' if why else 'caught':<7} {item['name']}: {item['suite']} exit={code}, "
                  f"{why or 'failed: ' + ', '.join(sorted(failed))}", flush=True)
            red += bool(why)
    print(f"CONTROLS caught={len(controls) - red} red={red}")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
