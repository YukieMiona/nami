#!/usr/bin/env python3
"""Find CJK text in the comments, docstrings and log text that a change adds.

Comments, docstrings, log messages and print banners are in English (AGENTS.md). User-facing text
(locales, prompts, persona text) and test literals can be in any language, so the check reads only
the lines that a diff adds, and in them only these parts:

- Python: comments, docstrings, and string literals inside a `print(...)` call or a logger call
  (`log.info`, `logger.warning`, `logging.error`, ...);
- shell, YAML, TOML, Dockerfile, PowerShell: `#` comments;
- JavaScript, TypeScript, Kotlin, CSS: `//` and `/* */` comments.

    python ops/check_cjk_comments.py --staged            # the staged change (pre-commit)
    python ops/check_cjk_comments.py --base origin/main  # the change since the merge base (CI)

A line that ends with the marker `cjk-ok: <reason>` passes (for example a pinned test literal in a
comment). It prints one line for each finding and ends with code 1. With no finding it prints
`CJK check: N added lines, no CJK in comments or log text` and ends with code 0.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

CJK = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff01-\uff60]")
MARKER = "cjk-ok:"
#: Quoted spans hold sample text (the bot speaks Chinese); the check removes them before it counts.
QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|“[^”]*”|「[^」]*」|『[^』]*』|《[^》]*》|（[^）]*）|'[^']*'")
WORD = re.compile(r"[A-Za-z]{2,}")
#: Paths whose text is user-facing or data; the check skips them.
SKIP = re.compile(r"^(locales/|prompts/|web-miuix/.*/res/values|docs/|.*\.(md|json|txt|csv|html|svg)$)")
HASH_COMMENT = (".sh", ".yml", ".yaml", ".toml", ".ps1", ".cfg", ".ini", ".env.example")
SLASH_COMMENT = (".js", ".mjs", ".ts", ".tsx", ".kt", ".kts", ".css", ".java")
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
LOG_OWNERS = {"log", "logger", "logging", "_log", "_logger", "LOG", "LOGGER"}

FIX = "write it in English, or move user-facing text to locales/ or prompts/"


def mostly_cjk(text: str) -> bool:
    """True when the text, without its quoted spans, has more CJK characters than twice its English words.

    An English comment that names a sample ("看完", the pair 小王 / 小李) passes; a comment or a
    docstring written in Chinese fails, also with a few English words in it."""
    bare = QUOTED.sub(" ", text)
    cjk = len(CJK.findall(bare))
    return cjk > 0 and cjk > 2 * len(WORD.findall(bare))


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout


def added_lines(diff: str) -> dict[str, set[int]]:
    """Map each file of a `git diff -U0` text to the numbers of its added lines (new side)."""
    out: dict[str, set[int]] = {}
    path, line = None, 0
    for row in diff.splitlines():
        if row.startswith("+++ "):
            name = row[4:].removesuffix("\t")  # git ends a name that has a space with a tab
            path = None if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            continue
        if row.startswith("@@"):
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", row)
            line = int(m.group(1)) if m else 0
            continue
        if path is None:
            continue
        if row.startswith("+"):
            out.setdefault(path, set()).add(line)
            line += 1
        elif row.startswith(" "):
            line += 1
    return out


def _is_log_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "print"
    if isinstance(func, ast.Attribute) and func.attr in LOG_METHODS:
        owner = func.value
        name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
        return name in LOG_OWNERS or name.endswith(("log", "logger", "LOG"))
    return False


def _python_spans(source: str) -> list[tuple[int, int, str, str]]:
    """Spans (first line, last line, kind, value) of the docstrings and of the strings in log and print calls."""
    spans: list[tuple[int, int, str, str]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return spans
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                value = first.value.value
                spans.append((first.lineno, first.end_lineno or first.lineno, "docstring", value))
        if isinstance(node, ast.Call) and _is_log_call(node):
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        spans.append((sub.lineno, sub.end_lineno or sub.lineno, "log or print text", sub.value))
    return spans


def python_findings(source: str, lines: set[int]) -> list[tuple[int, str]]:
    found: dict[int, str] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT and tok.start[0] in lines and mostly_cjk(tok.string):
                found[tok.start[0]] = "comment"
    except (tokenize.TokenError, IndentationError):
        pass
    for first, last, kind, value in _python_spans(source):
        touched = [n for n in range(first, last + 1) if n in lines]
        if not touched:
            continue
        if kind == "docstring":
            # A docstring keeps its line breaks: line i of the value is line first + i of the file.
            for i, row in enumerate(value.split("\n")):
                if first + i in lines and mostly_cjk(row):
                    found.setdefault(first + i, kind)
        elif mostly_cjk(value):
            found.setdefault(touched[0], kind)
    return sorted(found.items())


def other_findings(path: str, source: str, lines: set[int]) -> list[tuple[int, str]]:
    found = []
    hash_style = path.endswith(HASH_COMMENT) or Path(path).name in ("Dockerfile", "pre-commit", "pre-push")
    in_block = False
    for n, row in enumerate(source.splitlines(), 1):
        part = ""
        if hash_style:
            stripped = row.lstrip()
            if stripped.startswith("#"):
                part = stripped
            else:
                m = re.search(r"\s#\s", row)
                part = row[m.start():] if m else ""
        elif path.endswith(SLASH_COMMENT):
            if in_block:
                part = row
                in_block = "*/" not in row
            elif "/*" in row:
                part = row[row.index("/*"):]
                in_block = "*/" not in part
            else:
                m = re.search(r"(?<![:/])//", row)
                part = row[m.start():] if m else ""
        if n in lines and part and mostly_cjk(part):
            found.append((n, "comment"))
    return found


def check(files: dict[str, set[int]], read) -> list[str]:
    problems = []
    for path, lines in sorted(files.items()):
        if SKIP.match(path):
            continue
        source = read(path)
        if source is None:
            continue
        rows = source.splitlines()
        lines = {n for n in lines if n <= len(rows) and MARKER not in rows[n - 1]}
        if not lines:
            continue
        if path.endswith(".py"):
            hits = python_findings(source, lines)
        else:
            hits = other_findings(path, source, lines)
        for n, kind in hits:
            problems.append(f"{path}:{n}: CJK text in a {kind}: {rows[n - 1].strip()[:80]} -> {FIX}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--staged", action="store_true", help="Check the staged change.")
    group.add_argument("--base", help="Check the change since the merge base with this ref.")
    args = parser.parse_args(argv)
    root = Path(_git(["rev-parse", "--show-toplevel"], Path.cwd()).strip())
    if args.staged:
        diff = _git(["diff", "--cached", "-U0", "--no-color", "--diff-filter=AM"], root)

        def read(path: str) -> str | None:
            try:
                return _git(["show", f":{path}"], root)
            except subprocess.CalledProcessError:
                return None
    else:
        base = _git(["merge-base", args.base, "HEAD"], root).strip()
        diff = _git(["diff", "-U0", "--no-color", "--diff-filter=AM", base, "HEAD"], root)

        def read(path: str) -> str | None:
            try:
                return _git(["show", f"HEAD:{path}"], root)
            except subprocess.CalledProcessError:
                return None
    files = added_lines(diff)
    problems = check(files, read)
    for line in problems:
        print(line)
    if problems:
        return 1
    print(f"CJK check: {sum(map(len, files.values()))} added lines, no CJK in comments or log text")
    return 0


if __name__ == "__main__":
    sys.exit(main())
