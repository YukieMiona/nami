#!/usr/bin/env python3
"""Find the mistakes of the control app (web-miuix/) that a program can find.

    python ops/check_app_ui.py             # the tree of the current repository
    python ops/check_app_ui.py --staged    # the index, when the change touches the app (pre-commit)
    python ops/check_app_ui.py --root DIR  # another tree

Each rule is one entry of RULES: what it reads, its test, the fix that its message tells, and the
names that it does not check, each with a reason. The check reads the whole tree and has no list of
old findings. The rules of a page that need judgment are in web-miuix/README.md, section Design.
It prints one line for each finding and ends with code 1; with none it ends with code 0.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from itertools import pairwise
from pathlib import Path

KOTLIN = "web-miuix/src/wasmJsMain/kotlin/"
API = "app/control_api.py"
LANGUAGES = ("en", "zh", "zh-tw", "ja")
#: The catalog keys that the app can show, beside the values of PAGE_TEXTS and PAGE_NOTICES.
SERVED_PREFIXES = ("set_", "setgroup_", "choice_", "app_", "btn_tone_", "stats_kind_", "ago_")
#: The catalog keys that a model reads, not a person: the words of the app do not apply to them.
MODEL_KEYS = ("persona_", "quote_", "tag_")
#: A staged change of none of these paths cannot add a finding.
WATCHED = ("web-miuix/", "locales/", "app/", "ops/check_app_ui.py")


@dataclass(frozen=True)
class Item:
    """One thing that a rule reads. `place` is what a finding names, `name` what an exemption names
    (a Kotlin file or a catalog key)."""

    place: str
    name: str
    text: str
    lang: str = ""


def lex_kotlin(source: str) -> tuple[str, list[tuple[int, int, str]]]:
    """The code of a Kotlin file with its comments and the contents of its strings as spaces (same
    length and lines), and each string literal as (line, position of its first character, text). The
    text has no template parts (`$name`, `${...}`)."""
    code = list(source)
    literals: list[tuple[int, int, str]] = []
    size = len(source)

    def blank(start: int, end: int) -> None:
        for at in range(start, min(end, size)):
            if code[at] != "\n":
                code[at] = " "

    def comment_end(start: int) -> int:
        depth, at = 0, start
        while at < size:
            if source.startswith("/*", at):
                depth, at = depth + 1, at + 2
            elif source.startswith("*/", at):
                depth, at = depth - 1, at + 2
                if not depth:
                    break
            else:
                at += 1
        return at

    def scan(at: int, in_template: bool) -> int:
        depth = 0
        while at < size:
            char = source[at]
            if source.startswith("//", at):
                end = source.find("\n", at)
                end = size if end < 0 else end
                blank(at, end)
                at = end
            elif source.startswith("/*", at):
                end = comment_end(at)
                blank(at, end)
                at = end
            elif source.startswith('"""', at):
                at = string(at + 3, '"""')
            elif char == '"':
                at = string(at + 1, '"')
            elif char == "'":
                end = at + 1
                while end < size and source[end] != "'":
                    end += 2 if source[end] == "\\" else 1
                blank(at + 1, end)
                at = end + 1
            elif in_template and char == "}" and not depth:
                return at + 1
            else:
                depth += {"{": 1, "}": -1}.get(char, 0)
                at += 1
        return at

    def string(at: int, quote: str) -> int:
        first, begin, parts = at, at, []
        while at < size and not source.startswith(quote, at):
            simple = re.compile(r"\$[A-Za-z_]\w*").match(source, at)
            escaped = re.compile(r"\\u([0-9a-fA-F]{4})").match(source, at)
            if source.startswith("${", at):
                blank(begin, at)
                at = begin = scan(at + 2, True)
            elif quote == '"' and escaped:
                parts.append(chr(int(escaped.group(1), 16)))
                at = escaped.end()
            elif quote == '"' and source[at] == "\\":
                parts.append(source[at:at + 2])
                at += 2
            elif simple:
                at = simple.end()
            else:
                parts.append(source[at])
                at += 1
        blank(begin, at)
        literals.append((source.count("\n", 0, first) + 1, first, "".join(parts)))
        return at + len(quote)

    scan(0, False)
    return "".join(code), literals


@dataclass(frozen=True)
class KotlinFile:
    name: str
    path: str
    code: str
    literals: list[tuple[int, int, str]]

    def line(self, position: int) -> int:
        return self.code.count("\n", 0, position) + 1


class Tree:
    """The files that the rules read: `names` are the paths of the tree, `read` gives one of them."""

    def __init__(self, names: Iterable[str], read: Callable[[str], str]) -> None:
        self.names = sorted(names)
        self.read = read

    @cached_property
    def kotlin(self) -> list[KotlinFile]:
        paths = [p for p in self.names if p.startswith(KOTLIN) and p.endswith(".kt")]
        return [KotlinFile(p.removeprefix(KOTLIN), p, *lex_kotlin(self.read(p))) for p in paths]

    @cached_property
    def catalogs(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for lang in LANGUAGES:
            flat: dict[str, str] = {}
            todo = [json.loads(self.read(f"locales/{lang}.json"))]
            while todo:
                for key, value in todo.pop().items():
                    if isinstance(value, dict):
                        todo.append(value)
                    elif isinstance(value, str):
                        flat[key] = value
            out[lang] = flat
        return out

    @cached_property
    def python(self) -> list[ast.Module]:
        """The modules of app/ that have a string that starts with "app_" (the others name no key)."""
        sources = (self.read(p) for p in self.names if p.startswith("app/") and p.endswith(".py"))
        return [ast.parse(s) for s in sources if re.search(r"""["']app_""", s)]

    def table(self, name: str) -> dict[str, str]:
        """A table of the control API, as `PAGE_TEXTS` = {name in the app: catalog key}."""
        for node in ast.parse(self.read(API)).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
                return ast.literal_eval(node.value)
        return {}

    @cached_property
    def pages(self) -> dict[str, str]:
        return self.table("PAGE_TEXTS")

    def served_keys(self) -> list[str]:
        sent = set(self.pages.values()) | set(self.table("PAGE_NOTICES").values())
        return sorted(k for k in self.catalogs["en"] if k in sent or k.startswith(SERVED_PREFIXES))


def _catalog_items(tree: Tree, keys: Iterable[str]) -> Iterator[Item]:
    for key in keys:
        for lang in LANGUAGES:
            if key in tree.catalogs[lang]:
                yield Item(f"locales/{lang}.json: {key}", key, tree.catalogs[lang][key], lang)


def served_texts(tree: Tree) -> Iterator[Item]:
    yield from _catalog_items(tree, tree.served_keys())


def shown_texts(tree: Tree) -> Iterator[Item]:
    """The served texts and each string literal of the app."""
    yield from served_texts(tree)
    for file in tree.kotlin:
        for line, _, text in file.literals:
            yield Item(f"{file.path}:{line}", file.name, text)


def code_lines(tree: Tree) -> Iterator[Item]:
    for file in tree.kotlin:
        for number, row in enumerate(file.code.split("\n"), 1):
            if not row.startswith("import "):
                yield Item(f"{file.path}:{number}", file.name, row)


def functions(tree: Tree) -> Iterator[Item]:
    """Each top-level function of the app, with its code."""
    head = re.compile(r"^(?:(?:private|internal|public|data|enum) )*(?:fun|class|object) ", re.M)
    for file in tree.kotlin:
        starts = [m.start() for m in head.finditer(file.code)] + [len(file.code)]
        for start, end in pairwise(starts):
            yield Item(f"{file.path}:{file.line(start)}", file.name, file.code[start:end])


def _arguments(code: str, opened: int) -> list[tuple[int, int]]:
    """The spans of the arguments of the call whose "(" is at `opened`."""
    spans, depth, start = [], 0, opened + 1
    for at in range(opened, len(code)):
        if code[at] in "([{":
            depth += 1
        elif code[at] in ")]}":
            depth -= 1
            if not depth:
                spans.append((start, at))
                break
        elif code[at] == "," and depth == 1:
            spans.append((start, at))
            start = at + 1
    return [(a, b) for a, b in spans if code[a:b].strip()]


#: The calls that draw a button or give its label: the name of each label argument and its position.
BUTTONS = {"TextButton": {"text": 0}, "DialogButtons": {"back": 0, "done": 1}, "Question": {"button": 1}}


def button_labels(tree: Tree) -> Iterator[Item]:
    call = re.compile(r"(?<!fun )(?<!class )\b(" + "|".join(BUTTONS) + r")\(")
    for file in tree.kotlin:
        for match in call.finditer(file.code):
            spans = _arguments(file.code, match.end() - 1)
            named = {}
            for at, (start, end) in enumerate(spans):
                label = re.match(r"\s*(\w+)\s*=(?!=)", file.code[start:end])
                named[label.group(1) if label else at] = (start, end)
            for name, position in BUTTONS[match.group(1)].items():
                start, end = named.get(name) or named.get(position) or (0, 0)
                for line, first, text in file.literals:
                    if not start <= first < end:
                        continue
                    place = f"{file.path}:{line}"
                    if file.code[:first - 1].rstrip().endswith("texts[") and text in tree.pages:
                        for item in _catalog_items(tree, [tree.pages[text]]):
                            yield Item(f"{place} ({item.place})", item.name, item.text, item.lang)
                    else:
                        yield Item(place, file.name, text)


def unread_page_texts(tree: Tree) -> Iterator[Item]:
    """Each name of PAGE_TEXTS that no string literal of the app reads. A literal that names a field
    of an answer (`.text("title")`) or a value to compare with reads no page text; a literal that
    ends in "_" in `texts[...]` reads each name that starts with it."""
    exact, prefixes = set(), set()
    for file in tree.kotlin:
        for _, first, text in file.literals:
            before = file.code[:first - 1].rstrip()
            after = file.code[file.code.find('"', first) + 1:][:40].lstrip(" )\n")
            if before.endswith(("texts[", ".fill(")) and text.endswith("_"):
                prefixes.add(text)
            elif not (before.endswith(("==", "!=", ".text(", ".list(", ".obj(", ".flag(",
                                       ".number(", ".long("))
                      or after.startswith(("==", "!=", "->"))):
                exact.add(text)
    for name in tree.pages:
        if name not in exact and not name.startswith(tuple(prefixes)):
            yield Item(f"{API}: PAGE_TEXTS[{name!r}]", name, name)


def unread_app_keys(tree: Tree) -> Iterator[Item]:
    """Each `app_` key of the catalog that no code of app/ names, whole or as the start of an f-string."""
    named, prefixes = set(), set()
    for module in tree.python:
        for node in ast.walk(module):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                named.add(node.value)
            if isinstance(node, ast.JoinedStr) and node.values:
                first = node.values[0]
                if isinstance(first, ast.Constant) and str(first.value).startswith("app_"):
                    prefixes.add(str(first.value))
    for key in tree.catalogs["en"]:
        if key.startswith("app_") and key not in named and not key.startswith(tuple(prefixes)):
            yield Item(f"locales/*.json: {key}", key, key)


def labels(tree: Tree) -> Iterator[Item]:
    """The names of settings, groups, tabs and choice values."""
    keys = [k for k in tree.catalogs["en"]
            if (k.startswith("set_") and not k.endswith("_about"))
            or k.startswith(("setgroup_", "app_tab_", "choice_"))]
    yield from _catalog_items(tree, keys)


def worded_texts(tree: Tree) -> Iterator[Item]:
    yield from _catalog_items(tree, [k for k in tree.catalogs["en"] if not k.startswith(MODEL_KEYS)])


def matches(pattern: str, flags: int = 0) -> Callable[[Item], str | None]:
    """A test that finds `pattern` in the text of an item."""
    compiled = re.compile(pattern, flags)

    def test(item: Item) -> str | None:
        found = compiled.search(item.text)
        return found.group() if found else None

    return test


VAGUE = frozenset({"ok", "okay", "submit", "confirm", "yes", "done", "确定", "确认", "提交", "好的",
                   "是", "好", "完成", "確定", "確認", "はい", "完了", "決定", "送信"})
ACRONYMS = frozenset({"API", "CNY", "ID", "MIT", "UI", "URL"})
EMOJI = "[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]"
#: One word for each thing: per language, (other words for it, the word to use).
TERMS = {
    "en": ((r"\bproactive\b|messages? of her own", "own messages"), (r"\bspen[dt]\b", "cost")),
    "zh": (("贴纸", "表情包"), ("主动开口|主动发言|关怀", "主动消息"),
           ("费用|(?<![生形完造合组構构])成本", "花费")),
    "zh-tw": (("貼紙|表情包", "貼圖"), ("主動開口|主動發言|主動消息|關懷", "主動訊息"),
              ("費用|(?<![生形完造合組])成本", "花費")),
    "ja": (("ステッカー", "スタンプ"), ("自発発言|自発的な発言", "自発メッセージ"), ("コスト", "費用")),
}
LABEL_WIDTH = 40


def vague_word(item: Item) -> str | None:
    bare = item.text.strip().strip("!.。！").casefold()
    return item.text if bare in VAGUE else None


def all_caps(item: Item) -> str | None:
    if not item.lang:
        return ".uppercase()" if ".uppercase(" in item.text else None
    words = re.findall(r"(?<![A-Za-z0-9_])[A-Z]{2,}(?![A-Za-z0-9_])", item.text)
    return next((w for w in words if w not in ACRONYMS), None)


def served_and_code(tree: Tree) -> Iterator[Item]:
    yield from served_texts(tree)
    yield from code_lines(tree)


def two_primary(item: Item) -> str | None:
    found = re.findall(r"textButtonColorsPrimary|buttonColorsPrimary|DialogButtonRole\.Primary",
                       item.text)
    return f"{len(found)} filled buttons" if len(found) > 1 else None


def long_label(item: Item) -> str | None:
    width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in item.text)
    return f"{width} columns: {item.text}" if width > LABEL_WIDTH else None


def other_word(item: Item) -> str | None:
    # A placeholder ({spent}) is not a word of the text.
    text = re.sub(r"\{[^{}]*\}", " ", item.text)
    for pattern, word in TERMS[item.lang]:
        found = re.search(pattern, text, re.I)
        if found:
            return f"{found.group()}: use {word!r}"
    return None


@dataclass(frozen=True)
class Rule:
    name: str
    reads: Callable[[Tree], Iterable[Item]]
    test: Callable[[Item], str | None]
    fix: str
    exempt: Mapping[str, str] = field(default_factory=dict)


RULES = (
    Rule("separator", shown_texts, matches(r"(?<![·•・])[·•・](?![·•・])|(?<!\|)\|(?!\|)"),
         "give each fact its own line, or the right side of the row"),
    Rule("vague-button", button_labels, vague_word,
         "name the action of the button (Add, Save, Restart her)"),
    Rule("all-caps", served_and_code, all_caps,
         "write the word in normal case, or add a known acronym to ACRONYMS",
         {"set_LOG_LEVEL_about": "the levels are the words of the logs"}),
    Rule("x-not-y", shown_texts,
         matches(r",\s+not\b|\bnot (?:just|only)\b|\brather than\b|而不是|，不是|而非|ではなく|じゃなく", re.I),
         "say what the thing does, without the thing that it is not"),
    Rule("emoji", shown_texts, matches(EMOJI),
         "remove the emoji; a key that a Telegram button also has gets an app_ key of its own"),
    Rule("gradient", code_lines, matches(r"Brush\.\w*[Gg]radient\w*|\w*Gradient\("),
         "use one color of the theme",
         {"RoomPage.kt": "the light of a lamp in the picture of her room"}),
    Rule("two-primary", functions, two_primary,
         "one filled button for each view; the others are plain"),
    Rule("border", code_lines, matches(r"\.border\(|BorderStroke\b|\bdrawBorder\b"),
         "separate with a card or with space, not with a stroke"),
    Rule("badge", code_lines, matches(r"\b\w*Badge\w*\("), "say the state in words in its row"),
    Rule("monospace", code_lines, matches(r"FontFamily\.Monospace"), "use the font of the app"),
    Rule("weight-by-selection", code_lines, matches(r"fontWeight\s*=\s*if\b"),
         "show the chosen item with the control of miuix, not with a heavier font"),
    Rule("sparkle-icon", code_lines, matches(r"Symbol\.(?:Sparkle|Magic|AutoAwesome)\w*"),
         "use the icon of the thing"),
    Rule("unread-page-text", unread_page_texts, lambda item: item.text,
         "delete it from PAGE_TEXTS, and its catalog key when nothing else reads it"),
    Rule("unread-catalog-key", unread_app_keys, lambda item: item.text,
         "delete the key from the four catalogs"),
    Rule("long-label", labels, long_label,
         f"at most {LABEL_WIDTH} columns (a CJK character is 2); the rest goes in the note"),
    Rule("one-term", worded_texts, other_word, "use the same word for the same thing",
         {"set_DEBUG_TOPICS_about": "it names the topics of the log"}),
)


def check(tree: Tree) -> list[str]:
    problems = []
    for rule in RULES:
        for item in rule.reads(tree):
            found = None if item.name in rule.exempt else rule.test(item)
            if found:
                problems.append(f"{item.place}: [{rule.name}] {found} -> {rule.fix}")
    return problems


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true", help="Check the index (pre-commit).")
    group.add_argument("--root", type=Path, help="Check this folder, not the current repository.")
    args = parser.parse_args(argv)
    root = args.root or Path(_git(["rev-parse", "--show-toplevel"], Path.cwd()).strip())
    if args.staged:
        changed = _git(["diff", "--cached", "--name-only"], root).splitlines()
        if not any(name.startswith(WATCHED) for name in changed):
            print("App UI check: the staged change does not touch the app")
            return 0
        names = _git(["ls-files"], root).splitlines()
        # The hook gives the newest program also to a worktree of an old branch, and this check reads
        # the whole tree: a branch from before it has old findings that its change did not add.
        if "ops/check_app_ui.py" not in names:
            print("App UI check: this branch is older than the check")
            return 0

        def read(path: str) -> str:
            return _git(["show", f":{path}"], root)
    else:
        patterns = (KOTLIN + "**/*.kt", "locales/*.json", "app/**/*.py")
        names = [p.relative_to(root).as_posix() for pattern in patterns for p in root.glob(pattern)]

        def read(path: str) -> str:
            return (root / path).read_text(encoding="utf-8")
    if not any(name.startswith(KOTLIN) for name in names):
        print("App UI check: no control app in this tree")
        return 0
    tree = Tree(names, read)
    problems = check(tree)
    for line in problems:
        print(line)
    if problems:
        print(f"App UI check: {len(problems)} findings")
        return 1
    print(f"App UI check: {len(RULES)} rules, {len(tree.kotlin)} Kotlin files, no finding")
    return 0


if __name__ == "__main__":
    sys.exit(main())
