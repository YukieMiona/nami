#!/usr/bin/env python3
"""One owner module for each kind of setting row of the `plans` table.

A setting row of the `plans` table has a kind (`chat_tone`) and a key (the chat ID). The owner
module of a kind is the only module that writes rows of that kind, and the only module that
reads them; the other modules call the functions of the owner. When two modules write the same
row, each keeps its own format of the value, and a change of one does not reach the other.

`OWNERS` gives the owner of each kind. The check reads each module of `app/` and finds each call
that has the name of a kind as a text argument, for example `store.plans.put("chat_tone", ...)`:

- a call of `put` in a module that is not the owner is a write by a second module;
- another call in a module that is not the owner is a read, unless `READERS` lists the module and
  the kind with a reason. An entry of `READERS` that no call uses is also a problem.

What the check sees as the kind of a call: a text (`"chat_tone"`), an f-string with no
placeholder, a name that the module gives a kind text (`KIND = "chat_tone"`, at any level of the
module), and a name or `module.NAME` that the module imports from a module that gives it a kind
text. What it does not see:

- a kind that a function gets as an argument, or that is built at run time (an f-string with a
  placeholder, a join, a value from a dict);
- a kind in SQL text (`DELETE FROM plans WHERE kind = 'chat_tone'`);
- a name that two modules import in a chain (`from .a import KIND` in `b`, then from `b` in `c`).

Keep the name of a kind in the call, or in a constant of the owner module.

Only `app.names` folds the muted names setting. The check sees direct loops and comprehensions,
including `getattr` reads. It does not track aliases or calls through another function.

    python ops/row_owners.py          # the problems; exit code 1 if there is one

Standard library only. `tests/suites/test_suite_ops.py` (S43) runs `check()` on the code root.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

#: The kind of a row -> the module that writes and reads it.
OWNERS: dict[str, str] = {
    "chat_tone": "app.chat_settings",
    "chat_tone_pinned_until": "app.chat_settings",
    "chat_pacing": "app.chat_settings",
    "chat_locale": "app.chat_settings",
    "chat_proactive": "app.chat_settings",
    "config_override": "app.settings_table",
    # The format ({"ts", "max_id"}) and the read of the boundary are in the same module.
    "chat_context_reset": "app.db.messages",
    # The new ID of a moved group gives access: one writer.
    "group_moved": "app.db.store",
}

#: (module, kind) -> the reason that the module reads the rows of a kind that it does not own. Only
#: reads: a write by a second module is always a problem. Each reason says why the owner cannot do the read.
READERS: dict[tuple[str, str], str] = {
    ("app.i18n", "chat_locale"): "the locale of a chat for a text; i18n is in the settings layer, below chat_settings",
    ("app.tools", "chat_locale"): "the locale of the watch notes; tools is below the decide layer of chat_settings",
}

#: The names of the calls that write a row.
WRITES = frozenset({"put"})


def _modules(root: Path) -> dict[str, Path]:
    names: dict[str, Path] = {}
    for path in sorted((root / "app").rglob("*.py")):
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names[".".join(parts)] = path
    return names


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _text(node: ast.AST) -> str | None:
    """The value of a text or of an f-string with no placeholder; else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and all(isinstance(part, ast.Constant) for part in node.values):
        return "".join(str(part.value) for part in node.values)
    return None


def _constants(tree: ast.AST, owners: dict[str, str]) -> dict[str, str]:
    """Each name that the module gives a kind text, at any level: name -> kind."""
    found = {}
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = _text(node.value) if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None else None
        if value in owners:
            found.update({target.id: value for target in targets if isinstance(target, ast.Name)})
    return found


def _source(module: str, is_package: bool, node: ast.ImportFrom) -> str:
    """The dotted name of the module of a `from ... import`."""
    if not node.level:
        return node.module or ""
    base = module.split(".") if is_package else module.split(".")[:-1]
    base = base[: len(base) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _muted_folds(tree: ast.Module) -> list[int]:
    """Catch local folds in loops over the setting, including getattr and multiline comprehensions."""
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.For, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        sources = [node.iter] if isinstance(node, ast.For) else [g.iter for g in node.generators]
        reads_muted = any(
            getattr(part, "attr", None) == "muted_names" or _text(part) == "muted_names"
            or (isinstance(part, ast.Name) and part.id == "muted_names")
            for source in sources for part in ast.walk(source)
        )
        if reads_muted and any(isinstance(call, ast.Call) and _call_name(call) == "casefold" for call in ast.walk(node)):
            lines.append(node.lineno)
    return lines


def _model_reads(tree: ast.Module) -> list[int]:
    """Find a second JSON reader of generated answers. Other JSON sources include files and stored rows."""
    loads = {"loads"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "json":
            loads.update(a.asname for a in node.names if a.name == "loads" and a.asname)
    bad = {n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == "parse_json_object"}
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [n for n in ast.walk(scope) if isinstance(n, ast.Call) and _call_name(n) in loads]
        if not calls:
            continue
        names = {"answer", "model_output", "model_answer", "raw_answer", "llm_output", "completion"}
        # These readers receive a post, a saved file, a setting or a protocol frame.
        if scope.name not in {"parse_tweet_oembed", "parse_fxtwitter", "cached_watch", "load", "_read_clock",
                              "sse_payload", "_is_json", "_rows"}:
            names.update(("raw", "text", "output"))

        def generated(expr: ast.AST, names: set[str] = names) -> bool:
            for part in ast.walk(expr):
                if isinstance(part, ast.Name) and part.id in names:
                    return True
                if isinstance(part, ast.Call) and _call_name(part) in ("complete", "chat", "chat_with_tools"):
                    return True
            return False

        for stmt in ast.walk(scope):
            if isinstance(stmt, ast.Assign) and generated(stmt.value):
                names.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value and generated(stmt.value):
                names.add(stmt.target.id)
        bad.update(call.lineno for call in calls if generated(call))
    return sorted(bad)


def _uses(modules: dict[str, Path], trees: dict[str, ast.Module], owners: dict[str, str]) -> list[tuple[str, str, str, int]]:
    """Each call with the name of a kind as an argument: (module, kind, call name, line)."""
    constants = {module: _constants(tree, owners) for module, tree in trees.items()}
    found = []
    for module, tree in trees.items():
        names = dict(constants[module])  # name -> kind
        modules_of = {}  # alias -> module, for `module.NAME`
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                source = _source(module, modules[module].name == "__init__.py", node)
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name in constants.get(source, {}):
                        names[local] = constants[source][alias.name]
                    elif f"{source}.{alias.name}" in constants:
                        modules_of[local] = f"{source}.{alias.name}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    modules_of[alias.asname or alias.name] = alias.name
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for arg in [*node.args, *(keyword.value for keyword in node.keywords)]:
                kind = _text(arg)
                if isinstance(arg, ast.Name):
                    kind = names.get(arg.id)
                elif isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                    kind = constants.get(modules_of.get(arg.value.id, ""), {}).get(arg.attr)
                if kind in owners:
                    found.append((module, kind, _call_name(node), node.lineno))
    return found


def check(
    root: Path, owners: dict[str, str] = OWNERS, readers: dict[tuple[str, str], str] = READERS,
) -> list[str]:
    """The problems below `root`: one line each. An empty list is a pass."""
    modules = _modules(root)
    trees = {module: ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for module, path in modules.items()}
    problems = [f"{module}:{line} folds muted names outside app.names"
                for module, tree in trees.items() if module != "app.names" for line in _muted_folds(tree)]
    problems.extend(f"{module}:{line} reads model JSON outside app.model_json"
                    for module, tree in trees.items() if module != "app.model_json" for line in _model_reads(tree))
    used: set[tuple[str, str]] = set()
    for module, kind, name, line in _uses(modules, trees, owners):
        owner = owners[kind]
        if module == owner:
            continue
        if name in WRITES:
            problems.append(f"second writer: {module} writes {kind} at line {line} (call a function of {owner})")
        elif (module, kind) in readers:
            used.add((module, kind))
        else:
            problems.append(f"second reader: {module} reads {kind} at line {line} (call a function of {owner})")
    for key in sorted(set(readers) - used):
        problems.append(f"unused reader: {key[0]} -> {key[1]} (remove it from READERS)")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="the root of the repository")
    args = parser.parse_args(argv)
    problems = check(Path(args.root))
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
