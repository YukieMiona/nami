#!/usr/bin/env python3
"""The import-layer contract of `app/`: a module imports only from its own layer or a lower layer.

The layers, from the lowest to the highest:

    settings, storage, model, input, memory, her state, her own time, tools, decide, reply,
    her messages, owner view

`RULES` gives the layer of each module by a name pattern (`fnmatch`, the first match applies).
Patterns, not a file list: a new module in `app/db/` or `app/handlers/` gets the layer of its
package with no change here. A new module at the top of `app/` has no layer until you add a rule,
and the check fails until then: choose its layer on purpose.

Each import counts, also an import inside a function: an import in a function hides a cycle, but
it is still a dependency. An import under `if TYPE_CHECKING:` does not count: it runs only in a
type checker, so it can refer to a higher layer (an annotation only).

An import from a lower layer to a higher layer is a violation, unless `ALLOWED` lists the pair with
a reason. A loop that is by design (written in turn t, read in turn t+1) goes through the Store or
one event interface, not through an import. An entry of `ALLOWED` that no import uses any more is
also a problem: remove it, so that the list only shrinks.

Two modules never import each other, directly or through other modules, also not with an import
in a function: `cycles()` finds each strongly connected component of more than one module.

A module also imports no private name (`_name`) of another module, also not through a package
`__init__`. If another module needs the name by design, make it public in its owner; else
move the use into the owner. Ruff `PLC2701` cannot do this check: it ignores an import inside the
same top-level package, and each module here is in `app`. An access as `module._name` after
`import module` is not an import of a name; this check does not see it.

    python ops/import_layers.py          # the violations; exit code 1 if there is one
    python ops/import_layers.py --map    # the layer of each module

Standard library only. `tests/suites/test_suite_ops.py` runs `check()` on the code root.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import sys
from dataclasses import dataclass
from pathlib import Path

LAYERS: tuple[str, ...] = (
    "settings",
    "storage",
    "model",
    "input",
    "memory",
    "her state",
    "her own time",
    "tools",
    "decide",
    "reply",
    "her messages",
    "owner view",
)

#: (pattern, layer). The first pattern that matches a module name gives its layer.
#: The comment above each group gives the reason for the group.
RULES: tuple[tuple[str, str], ...] = (
    # settings: configuration, the locale catalogs, logs, and small shared types with no
    # dependency on the bot (`Refusal`, the readers of model JSON, `SystemPrompt`, the names
    # of /forgetme members, the prompt files and her persona text). Each other layer can read them.
    ("app", "settings"),
    ("app.config", "settings"),
    ("app.local_time", "settings"),
    ("app.settings_table", "settings"),
    ("app.i18n", "settings"),
    ("app.canned", "settings"),
    ("app.trace", "settings"),
    ("app.activity", "settings"),
    ("app.events", "settings"),
    ("app.looplag", "settings"),
    ("app.cost", "settings"),
    ("app.tg_errors", "settings"),
    ("app.refusal", "settings"),
    ("app.system_prompt", "settings"),
    ("app.model_json", "settings"),
    ("app.model_settings", "settings"),
    ("app.provider_keys", "settings"),
    ("app.prompt_files", "settings"),
    ("app.textutil", "settings"),
    ("app.holidays", "settings"),
    ("app.names", "settings"),
    ("app.near_text", "settings"),
    ("app.page_url", "settings"),
    ("app.persona_text", "settings"),
    # storage: the Store and its table groups (app/db/store.py is split into modules; each new module
    # in app/db/ is storage by this pattern).
    ("app.db", "storage"),
    ("app.db.*", "storage"),
    # model: the clients of the model and of the embedding service, their health, and the parser
    # of the reply text that the model writes.
    ("app.llm", "model"),
    ("app.llm_types", "model"),
    ("app.reply_model", "model"),
    ("app.providers", "model"),
    ("app.embedding", "model"),
    ("app.health", "model"),
    ("app.reply_parse", "model"),
    # input: what comes in from a chat: access, the message, quotes, media, voice, links, the
    # text of a web page, and the checks of a text before it is kept or said.
    ("app.access", "input"),
    ("app.group_moves", "input"),
    ("app.messages", "input"),
    ("app.quotes", "input"),
    ("app.input_checks", "input"),
    ("app.jev", "input"),
    ("app.media", "input"),
    ("app.media_prompts", "input"),
    ("app.clip_frames", "input"),
    ("app.speech", "input"),
    ("app.watch", "input"),
    ("app.link_digest", "input"),
    ("app.link_transport", "input"),
    ("app.price_hook", "input"),
    ("app.web_text", "input"),
    # memory: what she keeps from the chats: memories, recall, summaries, her notes, and what
    # one chat knows about her other chats.
    ("app.memory", "memory"),
    ("app.recall", "memory"),
    ("app.summaries", "memory"),
    ("app.notes", "memory"),
    ("app.dm_groups", "memory"),
    ("app.across_chats", "memory"),
    # her state: her day plan, her mood, her feelings about members, and the record of what
    # she did (with the limits and the words that it shares with her world), read in one place
    # for a prompt.
    ("app.planner", "her state"),
    ("app.feelings", "her state"),
    ("app.her_record", "her state"),
    ("app.her_snapshot", "her state"),
    ("app.her_state", "her state"),
    ("app.world_facts", "her state"),
    # her own time: what she does when nobody talks to her: her view, hobby, diary, cocoa,
    # room, reminders, her phone, and her world of blocks (the engine, its visits, and the
    # facts of her world that a chat reads: `world_chat`).
    ("app.own_view", "her own time"),
    ("app.hobby", "her own time"),
    ("app.diary", "her own time"),
    ("app.diary_evening", "her own time"),
    ("app.cocoa", "her own time"),
    ("app.room", "her own time"),
    ("app.reminders", "her own time"),
    ("app.phone_time", "her own time"),
    ("app.world", "her own time"),
    ("app.world.*", "her own time"),
    ("app.world_time", "her own time"),
    ("app.world_body", "her own time"),
    ("app.world_body_data", "her own time"),
    ("app.world_body_tool", "her own time"),
    ("app.world_body_visit", "her own time"),
    ("app.world_gates", "her own time"),
    ("app.world_note", "her own time"),
    ("app.world_prompt", "her own time"),
    ("app.world_room", "her own time"),
    ("app.world_chat", "her own time"),
    # tools: the tools that she calls while she writes a reply.
    ("app.tools", "tools"),
    ("app.outbound", "tools"),
    ("app.report_bug", "tools"),
    ("app.say_across", "tools"),
    ("app.voice", "tools"),
    ("app.sticker_note", "tools"),
    # decide: if she replies, and when: the reply decision, the end of an exchange, her
    # pacing, and the settings of one chat.
    ("app.decide", "decide"),
    ("app.closure", "decide"),
    ("app.pacing", "decide"),
    ("app.chat_settings", "decide"),
    # reply: the persona and the prompt of a reply.
    ("app.persona", "reply"),
    ("app.prompt_builder", "reply"),
    # her messages: the messages that she starts: proactive messages and follow-ups.
    ("app.proactive", "her messages"),
    ("app.follow_up", "her messages"),
    ("app.own_prompts", "her messages"),
    # owner view: the Telegram edge and what the owner sees: the handlers (also the reply
    # path in app/handlers/core.py, which is split into modules; each new module in app/handlers/ is
    # here by this pattern), the control app, the games and the entry point.
    ("app.handlers", "owner view"),
    ("app.handlers.*", "owner view"),
    ("app.control_api", "owner view"),
    ("app.game", "owner view"),
    ("app.main", "owner view"),
    ("app.setup", "owner view"),
)

#: (importer pattern, imported module) -> (the names that the import can take, the reason).
#: Only the names in the entry are allowed: a new name from the same module is a new violation.
#: `*` allows `import module` as a whole. Each reason says why the import cannot go.
#: The list has no entries: keep it empty (AGENTS.md rule 10).
ALLOWED: dict[tuple[str, str], tuple[frozenset[str], str]] = {}


@dataclass(frozen=True)
class Edge:
    """One import of an `app` module by another `app` module.

    `name` is the name that `from module import name` takes, or `*` for `import module` and for
    `from package import module`."""

    importer: str
    imported: str
    name: str
    line: int


def layer_of(module: str, rules: tuple[tuple[str, str], ...] = RULES) -> str | None:
    """The layer of `module` from `rules`, or None if no rule matches."""
    for pattern, layer in rules:
        if fnmatch.fnmatchcase(module, pattern):
            return layer
    return None


def module_names(root: Path) -> dict[str, Path]:
    """Each module of the `app` package below `root`, by its dotted name."""
    names: dict[str, Path] = {}
    for path in sorted((root / "app").rglob("*.py")):
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names[".".join(parts)] = path
    return names


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _runtime_imports(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """Each import statement, also in functions; not the body of `if TYPE_CHECKING:`."""
    found: list[ast.Import | ast.ImportFrom] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            stack.extend(node.orelse)
            continue
        stack.extend(ast.iter_child_nodes(node))
    return found


def edges(root: Path) -> list[Edge]:
    """Each import between two modules of `app` below `root`."""
    known = module_names(root)
    found: list[Edge] = []
    for module, path in known.items():
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in _runtime_imports(tree):
            targets: list[tuple[str, str]] = []
            if isinstance(node, ast.Import):
                targets = [(alias.name, "*") for alias in node.names]
            else:
                if node.level:
                    base = package.split(".")
                    base = base[: len(base) - (node.level - 1)]
                    source = ".".join(base + ([node.module] if node.module else []))
                else:
                    source = node.module or ""
                for alias in node.names:
                    sub = f"{source}.{alias.name}"
                    targets.append((sub, "*") if sub in known else (source, alias.name))
            for target, name in targets:
                # `import app.x.y` loads app.x.y; use the longest known prefix.
                while target and target not in known:
                    target = target.rpartition(".")[0]
                if target and target != module:
                    found.append(Edge(module, target, name, node.lineno))
    return found


def cycles(root: Path) -> list[list[str]]:
    """Each strongly connected component of more than one module, from the imports of `edges()`.

    An import in a function counts, as for the layers. Each component is a sorted list of module
    names; the list of components is sorted too."""
    graph: dict[str, set[str]] = {module: set() for module in module_names(root)}
    for edge in edges(root):
        graph[edge.importer].add(edge.imported)
    # Tarjan's algorithm, with an explicit stack: no recursion limit.
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: list[list[str]] = []
    for start in graph:
        if start in index:
            continue
        work: list[tuple[str, list[str]]] = [(start, sorted(graph[start]))]
        index[start] = low[start] = len(index)
        stack.append(start)
        on_stack.add(start)
        while work:
            node, todo = work[-1]
            if todo:
                nxt = todo.pop()
                if nxt not in index:
                    index[nxt] = low[nxt] = len(index)
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, sorted(graph[nxt])))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                part = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    part.append(top)
                    if top == node:
                        break
                if len(part) > 1:
                    found.append(sorted(part))
    return sorted(found)


def check(
    root: Path,
    rules: tuple[tuple[str, str], ...] = RULES,
    allowed: dict[tuple[str, str], tuple[frozenset[str], str]] = ALLOWED,
) -> list[str]:
    """The problems of the contract below `root`: one line each. An empty list is a pass."""
    problems: list[str] = []
    rank = {name: i for i, name in enumerate(LAYERS)}
    for module in module_names(root):
        if layer_of(module, rules) is None:
            problems.append(f"no layer: {module} (add a rule to RULES in ops/import_layers.py)")
    used: set[tuple[str, str, str]] = set()
    for edge in edges(root):
        if edge.name.startswith("_") and not edge.name.startswith("__"):
            problems.append(
                f"private import: {edge.importer} imports {edge.name} from {edge.imported} at line {edge.line}"
                " (make the name public in its owner, or move the use there)"
            )
        low, high = layer_of(edge.importer, rules), layer_of(edge.imported, rules)
        if low is None or high is None or rank[low] >= rank[high]:
            continue
        key = next(
            (
                (importer, imported)
                for (importer, imported), (names, _reason) in allowed.items()
                if imported == edge.imported and edge.name in names and fnmatch.fnmatchcase(edge.importer, importer)
            ),
            None,
        )
        if key is not None:
            used.add((*key, edge.name))
            continue
        problems.append(
            f"upward import: {edge.importer} ({low}) imports {edge.name} from {edge.imported} ({high})"
            f" at line {edge.line}"
        )
    for part in cycles(root):
        problems.append(f"import cycle: {' <-> '.join(part)} (move the shared part to a lower module)")
    for (importer, imported), (names, _reason) in allowed.items():
        for name in sorted(names):
            if (importer, imported, name) not in used:
                problems.append(f"unused exception: {importer} -> {imported}: {name} (remove it from ALLOWED)")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--map", action="store_true", help="print the layer of each module")
    args = parser.parse_args(argv)
    if args.map:
        for module in module_names(args.root):
            print(f"{layer_of(module) or '-':14} {module}")
        return 0
    problems = check(args.root)
    for line in problems:
        print(line)
    print(f"import layers: {len(problems)} problem(s), {len(ALLOWED)} allowed exception(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
