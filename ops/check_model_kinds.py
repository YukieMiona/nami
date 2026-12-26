"""Find model calls without a key group before they can use the default key."""

from __future__ import annotations

import ast
from pathlib import Path

from ops.import_layers import module_names

# Include the wrappers that forward a kind to the model. Calls without a kind use the client's default.
_CALLS = {"chat", "chat_with_tools", "stream", "complete", "describe_image", "ask_with_tools", "_compose", "_refresh_from_rows"}
# Each forwarding site has callers in the scan. The configured proactive kind is registered at startup.
_FORWARDED = {
    ("app.llm", "chat", "kind"), ("app.llm", "stream", "kind"), ("app.llm", "complete", "kind"),
    ("app.memory", "_refresh_from_rows", "kind"), ("app.proactive", "_compose", "call_kind"),
}


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Calls(ast.NodeVisitor):
    def __init__(self, module: str, tree: ast.Module, groups: dict[str, str]) -> None:
        self.module = module
        self.groups = groups
        self.function = ""
        self.problems: list[str] = []
        self.constants = {target.id: _literal(stmt.value) for stmt in tree.body if isinstance(stmt, ast.Assign)
                          for target in stmt.targets if isinstance(target, ast.Name) and target.id.isupper()}

    def _check(self, node: ast.expr) -> None:
        kind = _literal(node)
        if isinstance(node, ast.Name):
            if (self.module, self.function, node.id) in _FORWARDED:
                return
            kind = self.constants.get(node.id)
        if not kind or kind not in self.groups:
            self.problems.append(f"{self.module}:{node.lineno}: register {kind or 'dynamic kind'} in USE_GROUPS or check its caller")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        previous, self.function = self.function, node.name
        if node.name in _CALLS:
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
                if arg.arg == "kind" and default is not None and not (isinstance(default, ast.Constant) and default.value is None):
                    self._check(default)
        self.generic_visit(node)
        self.function = previous

    def visit_Call(self, node: ast.Call) -> None:
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        # The SDK stream takes wire fields, not a model call kind.
        if self.module == "app.reply_model" and name == "stream" and isinstance(node.func, ast.Attribute) and getattr(node.func.value, "attr", "") == "messages":
            self.generic_visit(node)
            return
        if name in _CALLS:
            for arg in node.keywords:
                if arg.arg == "kind":
                    self._check(arg.value)
                elif arg.arg is None and (self.module, self.function) not in {
                    ("app.tools", "ask_with_tools"), ("app.llm", "chat_with_tools"),
                }:
                    self._check(arg.value)
        self.generic_visit(node)


def check(root: Path, groups: dict[str, str]) -> list[str]:
    problems = []
    for module, path in module_names(root).items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        calls = _Calls(module, tree, groups)
        calls.visit(tree)
        problems.extend(calls.problems)
    return problems
