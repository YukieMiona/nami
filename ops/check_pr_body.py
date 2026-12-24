#!/usr/bin/env python3
"""Check that a PR body has the sections of `AGENTS.md`, "Commits and pull requests".

The sections are `Why`, `What`, `Reproduction`, `Verification` and `Uncertainty`. Each one
must have text that is not a template comment. `Reproduction` must have a command (in
backticks or in a code block) or the words `Not applicable:` with a reason. `Verification` must have a
`SUMMARY pass=` line of a suite run or the words `Not applicable:` with a reason (a run that printed
no `SUMMARY` line was taken for a pass).

    python ops/check_pr_body.py --pr 564        # reads the body with `gh pr view`
    python ops/check_pr_body.py < body.md       # reads the body from stdin

With `PR_BODY` in the environment and no `--pr`, the program reads that variable, and the title from `PR_TITLE`.
It prints one line for each problem and ends with code 1. With no problem it prints
`PR body: 5 sections present` and ends with code 0. Run it before each merge.

The repository is public. So the body also must not have a private detail (a home or workspace path, a
tailnet address or a Windows user folder), must not have more than PROSE_CHARS characters of text outside
`<details>` blocks and code blocks (put long output, tables and lists there), and must not use the
filler phrases of FILLER, and must not give a person as the source of a rule (ATTRIBUTION).

It also prints `PR body: the merge closes #N` for each issue that GitHub closes at the merge
(the words close, fix and resolve in each form, before `#N`). A close word in a line with
other text is a problem: GitHub closes the issue there too ("Fixes #519 is not claimed" closed #519).
A body with no close word and no `Refs #N` line is a problem too: the merge then closes nothing and links
to no issue, and the issue stays open.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

#: The types of a commit subject (Conventional Commits) and its longest text.
TYPES = ("feat", "fix", "refactor", "perf", "test", "docs", "chore", "build", "ci")
TITLE_CHARS = 72
_TITLE = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([a-z0-9_,/-]+\))?!?: \S.*[^.\s]")
SECTIONS = ("Why", "What", "Reproduction", "Verification", "Uncertainty")
#: The shortest reason that `Not applicable:` accepts, in characters.
REASON_CHARS = 10
_HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_COMMAND = re.compile(r"`[^`\n]+`|```.+?```", re.DOTALL)
_NOT_APPLICABLE = re.compile(r"not applicable:\s*(.+)", re.IGNORECASE)
_SUMMARY = re.compile(r"SUMMARY pass=\d+ fail=\d+")
# The lines after the last section that are not its text: the issue reference and the attribution line.
# The close words of GitHub, then an optional colon, then `#N` or `owner/repo#N`.
_CLOSE = re.compile(
    r"(?<![\w/-])(close[sd]?|fix(?:e[sd])?|resolve[sd]?):?[ \t]+((?:[\w.-]+/[\w.-]+)?#(\d+))\b", re.IGNORECASE)
# Code: a fenced block or a code span (not read for close words).
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
# A reference to the task issue that does not close it: `Refs #N` at the start of a line.
_REFS = re.compile(r"^[ \t]*[-*]?[ \t]*Refs:?[ \t]+(?:[\w.-]+/[\w.-]+)?#\d+", re.MULTILINE | re.IGNORECASE)
_TRAILER = re.compile(r"^[ \t]*(?:(?:Fixes|Refs|Closes)[ \t]+#\d*.*|\U0001F916.*)$", re.MULTILINE | re.IGNORECASE)


#: The most characters of text outside `<details>` blocks and code blocks (2026-11-22: the PRs that a reader
#: could follow had 1,200 to 2,900; the ones with a list of each changed file had 6,000 to 8,000). Long output,
#: tables and lists go in `<details>`. A list of each changed file is not needed: the diff has it.
PROSE_CHARS = 3000
_DETAILS = re.compile(r"<details>.*?</details>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```.*?```", re.DOTALL)
# Details that must not be in a public text: a home or workspace path, a tailnet (CGNAT) address, a Windows
# user folder.
PRIVATE = (
    ("a home path", re.compile(r"(?<![\w.])/(?:root|home/[A-Za-z0-9_.-]+)/")),
    ("a workspace path", re.compile(r"Desktop[/\\]Project")),
    ("a tailnet address", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("a Windows user folder", re.compile(r"[A-Za-z]:[\\/]Users[\\/]", re.IGNORECASE)),
)
# A rule given with a person as its source, in place of the rule and its reason. The repository is public:
# write the rule, its reason and the issue number. The patterns are written so that this file does not match them.
ATTRIBUTION = (
    re.compile(r"\b[Oo]wner[ ]decision"),
    # Not a call or a tuple (`f(owner, x)`): a date or an issue after the comma, and no name or bracket before.
    re.compile(r"(?<![\w(\[])[(][Oo]wner(?:,[ ](?:20\d\d|#\d)|[)])"),
    re.compile(r"\b[Tt]he[ ]owner[ ](?:asked|wants|said|chose)\b"),
    re.compile(r"\bMaintainer,[ ]20\d\d"),
)


def attributions(text: str) -> list[str]:
    """Each form of ATTRIBUTION that `text` has, as found."""
    return [m.group(0) for pattern in ATTRIBUTION for m in pattern.finditer(text or "")]


# Words that say nothing about the change and that mark a text that a model wrote with no editing.
FILLER = ("comprehensive", "robust", "seamless", "leverage", "delve", "in summary",
          "ensures that", "it's worth noting", "it is worth noting", "game-changer", "best practices")


# A sentence that starts with the PR itself ("This PR adds ...") in place of the change.
_OPENER = re.compile(r"(?:^|[.!?:]\s+|\n\s*[-*]?\s*)this (?:pr|pull request|change) "
                     r"(?:adds|introduces|implements|updates|aims|is designed)", re.MULTILINE)


def prose_chars(body: str) -> int:
    """The characters of text outside template comments, `<details>` blocks, code blocks, headings and the
    trailer, with runs of white space counted as one."""
    text = _FENCE.sub("", _DETAILS.sub("", _TRAILER.sub("", _COMMENT.sub("", body or ""))))
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    return len(" ".join(" ".join(lines).split()))


def sections(body: str) -> dict[str, str]:
    """The text of each `## ` section of `body`, without template comments. The key is the heading in lower case."""
    text = _TRAILER.sub("", _COMMENT.sub("", body or ""))
    found = list(_HEADING.finditer(text))
    out: dict[str, str] = {}
    for index, heading in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(text)
        out.setdefault(heading.group(1).strip().lower(), text[heading.end():end].strip())
    return out


def problems(body: str) -> list[str]:
    """One line for each rule that `body` does not obey. Empty when the body is complete."""
    have = sections(body)
    out = []
    for name in SECTIONS:
        if name.lower() not in have:
            out.append(f"section missing: add `## {name}`")
        elif not have[name.lower()]:
            out.append(f"section empty: write `## {name}`")
    text = have.get("reproduction", "")
    if text:
        reason = _NOT_APPLICABLE.search(text)
        if reason:
            if len(reason.group(1).strip()) < REASON_CHARS:
                out.append("`## Reproduction`: give the reason after `Not applicable:`")
        elif not _COMMAND.search(text):
            out.append(
                "`## Reproduction`: give the command that shows the behavior (in backticks) and its output "
                "before and after the change, or write `Not applicable: <reason>`"
            )
    text = have.get("verification", "")
    if text and not _SUMMARY.search(text):
        reason = _NOT_APPLICABLE.search(text)
        if not reason or len(reason.group(1).strip()) < REASON_CHARS:
            out.append(
                "`## Verification`: give the `SUMMARY pass=<n> fail=<n>` line of each suite run, "
                "or write `Not applicable: <reason>`"
            )
    closed = closes(body)
    if not closed and not _REFS.search(_CODE.sub(" ", _COMMENT.sub("", body or ""))):
        out.append("no `Fixes #<n>` and no `Refs #<n>` line: name the task issue on its own line")
    for issue, own_line in closed:
        if not own_line:
            out.append(f"a close word before {issue} in a line with other text closes {issue} at the merge: put "
                       f"`Fixes {issue}` on its own line, or write the issue with no close word")
    text = _COMMENT.sub("", body or "")
    for what, pattern in PRIVATE:
        if pattern.search(text):
            out.append(f"the body has {what}: the repository is public; write the thing in general words")
    found = attributions(_CODE.sub(" ", text))  # a form in a code span or block is a name of it, not a use
    if found:
        out.append(f"the body gives a person as the source of a rule {found}: write the rule, its reason and the issue")
    count = prose_chars(body)
    if count > PROSE_CHARS:
        out.append(f"{count} characters of text outside `<details>` and code blocks (at most {PROSE_CHARS}): keep the "
                   "decisions and the evidence, put long output, tables and lists in `<details>`, and do not list "
                   "each changed file")
    low = _CODE.sub(" ", text).casefold()
    used = [word.strip() for word in FILLER if word in low]
    used += [m.group(0).strip(" .!?:-*\n") for m in _OPENER.finditer(low)]
    if used:
        out.append(f"filler words {used}: say the thing itself")
    return out


def closes(body: str) -> list[tuple[str, bool]]:
    """Each issue that the merge closes (`#519` or `owner/repo#519`), and whether its line has only close
    references (`Fixes #519`, `- Closes #519.`, `Fixes #12, fixes #13`). Template comments and code (in
    backticks or in a code block) do not count: GitHub does not read them either."""
    text = _CODE.sub(lambda m: " " * len(m.group(0)), _COMMENT.sub("", body or ""))
    out = []
    for match in _CLOSE.finditer(text):
        start = text.rfind("\n", 0, match.start()) + 1
        end = text.find("\n", match.end())
        line = text[start:len(text) if end < 0 else end]
        rest = _CLOSE.sub("", line).replace(" and ", " ").strip(" \t*->.,;")
        out.append((match.group(2), not rest))
    return out


def title_problem(title: str) -> str:
    """What is wrong with the title of a PR, which becomes the subject of the commit; "" for a good one.

    `scripts/changelog.py` skips a subject with a different form, and no line tells it."""
    if not _TITLE.fullmatch(title):
        return f"the title must be <type>(<area>): <what changes>, with a type of {', '.join(TYPES)}: {title!r}"
    if len(title) > TITLE_CHARS:
        return f"the title has {len(title)} characters (at most {TITLE_CHARS})"
    return ""


def _title_and_body_of(pr: int) -> tuple[str, str]:
    done = subprocess.run(
        ["gh", "pr", "view", str(pr), "--json", "title,body", "--jq", ".title, .body"],
        capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"cannot read PR {pr} with gh (code {done.returncode}); give the body on stdin")
    title, _, body = done.stdout.partition("\n")
    return title, body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pr", type=int, default=0, help="the number of the PR; the body comes from `gh pr view`")
    args = parser.parse_args(argv)
    if args.pr:
        title, body = _title_and_body_of(args.pr)
    elif "PR_BODY" in os.environ:
        title, body = os.environ.get("PR_TITLE", ""), os.environ["PR_BODY"]
    else:
        title, body = "", sys.stdin.read()
    found = problems(body)
    if title and (wrong := title_problem(title)):
        found.append(wrong)
    for issue, _ in closes(body):
        print(f"PR body: the merge closes {issue}")
    for line in found:
        print(f"PR body: {line}")
    if not found:
        print(f"PR body: {len(SECTIONS)} sections present")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
