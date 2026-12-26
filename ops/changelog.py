#!/usr/bin/env python3
"""Add the merged PRs since the last release tag to the "Unreleased" section of CHANGELOG.md.

Usage:
  python ops/changelog.py [--since REV] [--write]

The lines are the first-parent commit subjects in <last tag>..HEAD, newest first.
--since REV replaces the last tag (for example when the repository has no tag yet).
Only user-visible subjects count: feat goes to Added, fix to Fixed, perf and any
subject with `!` to Changed. Other types (docs, test, refactor, chore, ci, build,
style) are left out. A subject whose PR number is already in the section is skipped.
Without --write, the program prints the new "Unreleased" section and changes no file.

The program runs only read-only git commands. It writes nothing about a deploy.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "docs" / "CHANGELOG.md"
GROUPS = ("Added", "Changed", "Fixed")
SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?: (?P<text>.+)$")
PR = re.compile(r"\(#(\d+)\)")
HEADING = "## Unreleased"


class ChangelogError(Exception):
    """A refusal with a message for the maintainer."""


def git(*args: str, ok: tuple[int, ...] = (0,)) -> str:
    done = subprocess.run(
        ["git", *args], capture_output=True, text=True, encoding="utf-8",
        errors="replace", cwd=CHANGELOG.parent,
    )
    if done.returncode not in ok:
        raise ChangelogError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def last_tag() -> str:
    tag = git("describe", "--tags", "--abbrev=0", "--match", "v*", ok=(0, 128))
    if not tag:
        raise ChangelogError("the repository has no tag v*: give --since REV")
    return tag


def classify(subject: str) -> tuple[str, str] | None:
    """Return (group, line) for a user-visible subject, or None."""
    match = SUBJECT.match(subject)
    if not match:
        return None
    kind, bang = match["type"], bool(match["bang"])
    if kind == "feat":
        group = "Changed" if bang else "Added"
    elif kind == "fix":
        group = "Changed" if bang else "Fixed"
    elif kind == "perf" or (bang and kind not in ("docs", "test", "ci", "chore", "style")):
        group = "Changed"
    else:
        return None
    text = match["text"]
    if match["scope"]:
        text = f"{match['scope']}: {text}"
    return group, f"- {text[0].upper()}{text[1:]}"


def unreleased(text: str) -> tuple[int, int, dict[str, list[str]]]:
    """Return (start, end, groups) of the Unreleased section: line indexes and its lines per group."""
    rows = text.split("\n")
    if HEADING not in rows:
        raise ChangelogError(f"CHANGELOG.md has no line `{HEADING}`")
    start = rows.index(HEADING)
    end = next((i for i in range(start + 1, len(rows)) if rows[i].startswith("## ")), len(rows))
    groups: dict[str, list[str]] = {name: [] for name in GROUPS}
    current = None
    for row in rows[start + 1:end]:
        if row.startswith("### "):
            current = row[4:].strip()
            groups.setdefault(current, [])
        elif row.startswith("- ") and current:
            groups[current].append(row)
        elif row.strip():
            raise ChangelogError(f"the Unreleased section has a line outside a group: {row!r}")
    return start, end, groups


def render(groups: dict[str, list[str]]) -> list[str]:
    out = [HEADING, ""]
    for name in GROUPS:
        if groups.get(name):
            out += [f"### {name}", "", *groups[name], ""]
    return out if len(out) > 2 else [HEADING, ""]


def build(text: str, since: str | None) -> str:
    """Return the new text of CHANGELOG.md."""
    start, end, groups = unreleased(text)
    known = {number for lines in groups.values() for line in lines for number in PR.findall(line)}
    base = since or last_tag()
    subjects = git("log", "--first-parent", "--format=%s", f"{base}..HEAD").split("\n")
    fresh: dict[str, list[str]] = {name: [] for name in GROUPS}
    for subject in subjects:
        hit = classify(subject) if subject else None
        if not hit:
            continue
        numbers = PR.findall(subject)
        if numbers and numbers[-1] in known:
            continue
        fresh[hit[0]].append(hit[1])
    for name in GROUPS:
        groups[name] = fresh[name] + groups[name]
    rows = text.split("\n")
    return "\n".join(rows[:start] + render(groups) + rows[end:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--since", metavar="REV", help="start after this revision (default: the last tag v*)")
    parser.add_argument("--write", action="store_true", help="change CHANGELOG.md")
    args = parser.parse_args(argv)
    try:
        old = CHANGELOG.read_bytes().decode("utf-8")
        new = build(old, args.since)
        if new == old:
            print("CHANGELOG.md has these changes already: nothing changed")
            return 0
        if not args.write:
            start, end, _ = unreleased(new)
            sys.stdout.write("\n".join(new.split("\n")[start:end]) + "\n")
            return 0
        CHANGELOG.write_bytes(new.encode("utf-8"))
        print("added the new lines to the Unreleased section of CHANGELOG.md")
        return 0
    except (ChangelogError, OSError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
