"""Typed readers for JSON that a model wrote (AGENTS.md rule 4: model output is untrusted input).

A parser gives the value, or a `Refused` with the reason. It never raises. Each text of the value can be written to
SQLite, to a file and to an HTTP request (`whole_text`). The reasons:

- `empty`: no text, or a value that is not text;
- `not_json`: no JSON in the text (also a number with more digits than Python reads, or a nesting
  that is too deep);
- `null`: the answer is only `null`;
- `not_finite`: a number anywhere in the value is `NaN`, `Infinity` or outside the float range
  (`1e999`);
- `not_an_object`: an object was asked for, and the answer is a list, a string or a number.

The readers `get_object` and `get_list` read one key of a parsed object. They give None
when the key is absent, is `null` or has a different type, so `x or {}` is safe after them.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Refused:
    """A model answer that a parser did not accept, and why (see the module docstring)."""

    reason: str


class _NotFinite(Exception):
    """A number that is not finite; it stops `json.loads` at once."""


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _NotFinite
    return value


def _no_constant(_name: str) -> float:
    # `NaN`, `Infinity` and `-Infinity` are not JSON; Python reads them unless told not to.
    raise _NotFinite


def _finite_or_none(value: Any) -> Any:
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _whole(value: Any) -> Any:
    return value.encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else value


def _read(text: str, allow_non_finite: bool) -> Any | Refused:
    try:
        if allow_non_finite:
            return json.loads(text)
        return json.loads(text, parse_float=_finite_float, parse_constant=_no_constant)
    except _NotFinite:
        return Refused("not_finite")
    except (ValueError, RecursionError):
        # ValueError covers JSONDecodeError and an integer with more digits than Python reads.
        return Refused("not_json")


#: The start of an object, or of a list of objects or texts. A note such as [note] and a face such as {^_^} or :[ is prose.
_JSON_START = re.compile(r'\{\s*"|(?<!:)\[\s*[{"]')


_JSON_MARK = re.compile(r'"(?:[^"\\]|\\.)*"|["{}\[\]]', re.DOTALL)


def _is_cut(text: str, end: int) -> bool:
    """True when the text stops inside a JSON value that starts before `end`: a text or a bracket is still open.

    A value that is not valid but has its end (a comma too many, a `None`, a note on the format) is not a cut.
    """
    at = 0
    while (start := _JSON_START.search(text, at)) and start.start() < end:
        depth = 0
        for mark in _JSON_MARK.finditer(text, start.start()):
            if mark[0] == '"':
                return True
            depth += {"{": 1, "[": 1, "}": -1, "]": -1}.get(mark[0], 0)
            if not depth:
                at = mark.end()
                break
        else:
            return True
    return False


def _decode(raw: Any, *, allow_non_finite: bool) -> Any | Refused:
    """Decode the outer value only. The caller cleans its fields before use."""
    if not isinstance(raw, str) or not raw.strip():
        return Refused("empty")
    text = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    value = _read(text, allow_non_finite)
    if value == Refused("not_json"):
        for start, closer in sorted((text.find(a), b) for a, b in ("{}", "[]") if a in text):
            found = _read(text[start : text.rfind(closer) + 1], allow_non_finite)
            if found != Refused("not_json"):
                # A list inside a cut object is not a bare answer. An object is the answer, also with prose after it.
                return value if _is_cut(text, start if isinstance(found, dict) else len(text)) else found
    return value


def parse_value(raw: Any, *, null_non_finite: bool = False) -> Any | Refused:
    """The JSON value of a model answer, also inside a Markdown fence or prose.

    With `null_non_finite`, a number that is not finite becomes None and the answer is not refused:
    for a caller that checks each value and drops only the bad one (`world_note.clean_note`).
    """
    value = _decode(raw, allow_non_finite=null_non_finite)
    if isinstance(value, Refused):
        return value
    try:
        value = _clean(value)
    except RecursionError:
        return Refused("not_json")
    return Refused("null") if value is None else value


def parse_object(raw: Any, *, null_non_finite: bool = False) -> dict[str, Any] | Refused:
    """The JSON object of a model answer (as `parse_value`), or Refused."""
    value = parse_value(raw, null_non_finite=null_non_finite)
    if isinstance(value, (Refused, dict)):
        return value
    return Refused("not_an_object")


def parse_arguments(raw: Any) -> dict[str, Any] | Refused:
    """The arguments of a tool call: the whole text is one JSON object; an empty text or None is `{}`.

    No fence and no prose are removed, so a tool never runs on arguments that the model did not
    give. A number that is not finite becomes None: the tool sees a missing value and gives its own
    refusal, and the call in the history can be written as JSON again (`Infinity` is not JSON).
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if not isinstance(raw, (dict, str)):
        return Refused("not_an_object")
    try:
        value = _clean(raw if isinstance(raw, dict) else json.loads(raw))
    except (ValueError, RecursionError):
        return Refused("not_json")
    return value if isinstance(value, dict) else Refused("not_an_object")


#: The levels of objects and lists that a copy of a parsed value has at most. The deepest text that a caller reads is at
#: level 7 (a paragraph of an article in a quoted post on X). The arguments of a tool have 2 levels at most.
MAX_LEVELS = 100


def _copy(change: Callable[[Any], Any], value: Any, levels: int = MAX_LEVELS) -> Any:
    """A parsed JSON value with `change` applied to each key and to each value that is no object and no list.

    A value with more than `MAX_LEVELS` levels raises RecursionError, as `json.loads` does for a deep text. The copy must
    not go to the recursion limit of Python: the garbage collector can run there, and each finalizer and callback that
    it calls then fails."""
    if not isinstance(value, (dict, list)):
        return change(value)
    if levels == 0:
        raise RecursionError(f"more than {MAX_LEVELS} levels")
    if isinstance(value, dict):
        return {change(k): _copy(change, v, levels - 1) for k, v in value.items()}
    return [_copy(change, v, levels - 1) for v in value]


def whole_text(value: Any) -> Any:
    """A parsed JSON value with `?` in the place of each half of a surrogate pair in its texts (`"\\ud800"` is JSON).
    SQLite and an HTTP request cannot write such a half: they raise UnicodeEncodeError. It raises as `_copy` does."""
    return _copy(_whole, value)


def _clean(value: Any) -> Any:
    """`whole_text`, and None in the place of each number that is not finite. It raises as `_copy` does."""
    return _copy(lambda v: _whole(_finite_or_none(v)), value)


def get_object(data: Any, key: str) -> dict[str, Any] | None:
    """`data[key]` when `data` is an object and the value is an object, else None."""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else None


def get_list(data: Any, key: str) -> list[Any] | None:
    """`data[key]` when `data` is an object and the value is a list, else None."""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, list) else None


@dataclass(frozen=True)
class Extraction:
    memories: list[str | dict]
    slangs: list[tuple[str, str]]
    thoughts: list[dict]
    dropped: int
    restricted: int
    dropped_fields: tuple[str, ...]


def memory_text(item: dict) -> str:
    text = item.get("text") or item.get("fact") or item.get("memory") or item.get("content")
    return text if isinstance(text, str) else ""


def _restrict(item: dict) -> bool:
    """Make a label that is not one of the known words `avoid`, and tell if it was changed. No label means public."""
    privacy = item.get("privacy")
    if privacy is None or privacy == "":
        return False
    if isinstance(privacy, str) and privacy.strip().lower() in ("public", "avoid", "private"):
        return False
    item["privacy"] = "avoid"
    return True


def _fact_field(value: Any) -> Any:
    # A non-finite privacy label must never become null: null means public.
    if isinstance(value, float) and not math.isfinite(value):
        raise _NotFinite
    return _whole(value)


_TEXT_KEYS = ("text", "fact", "memory", "content", "term", "meaning")


def _has_content(item: Any, level: int = 0) -> bool:
    """False for a placeholder: a blank text, or an object with only blank texts, numbers and a label."""
    if level > MAX_LEVELS:
        return True
    if isinstance(item, dict):
        # A number is content only as the text: in `msg_id` it says nothing.
        return any(key in _TEXT_KEYS if isinstance(value, (bool, int, float)) else _has_content(value, level + 1) for key, value in item.items() if key != "privacy")
    return bool(item.strip()) if isinstance(item, str) else bool(item)


def _usable_items(items: list) -> list:
    kept = []
    for item in items:
        try:
            kept.append(_copy(_fact_field, item, MAX_LEVELS - 2))
        except (_NotFinite, RecursionError):
            continue
    return kept


def parse_extraction(raw: Any) -> Extraction | Refused:
    """The facts, terms and thoughts of one answer. A bare list is the older format for facts.

    One bad item, or one bad field beside a good one, is dropped and counted: a refused answer is asked again, and after
    three of them the lines are skipped, so a hard check here loses the good facts.
    """
    data = _decode(raw, allow_non_finite=True)
    if isinstance(data, Refused):
        return data
    if isinstance(data, list):
        data = {"memories": data}
    fields = ("memories", "slangs", "thoughts")
    if not isinstance(data, dict) or (data and not any(k in data for k in fields)):
        return Refused("extraction")
    if data and not any(isinstance(data.get(k), list) for k in fields):
        return Refused("expected_list")
    groups = [get_list(data, k) or [] for k in fields]
    facts, terms, notes = map(_usable_items, groups)
    memories = [item for item in facts if (item.strip() if isinstance(item, str) else isinstance(item, dict) and memory_text(item).strip())]
    thoughts = [item for item in notes if isinstance(item, dict) and memory_text(item).strip()]
    # A term can be a number: 666.
    slangs = [(str(t["term"]).strip(), str(t["meaning"]).strip()) for t in terms
              if isinstance(t, dict) and all(isinstance(t.get(k), str) or type(t.get(k)) is int for k in ("term", "meaning"))]
    kept = (memories, slangs, thoughts)
    # A text in place of a term or a thought, such as "none", holds nothing to ask again for.
    if not any(kept) and any(_has_content(item) for group in groups for item in group if group is groups[0] or isinstance(item, dict)):
        return Refused("no_usable_items")
    # A list or an unknown word as the label was stored as public before.
    restricted = sum(_restrict(item) for item in (*memories, *thoughts) if isinstance(item, dict))
    drops = {key: len(group) - len(items) if isinstance(data.get(key), list) else int(bool(data.get(key)))
             for key, group, items in zip(fields, groups, kept, strict=True)}
    return Extraction(memories, slangs, thoughts, sum(drops.values()), restricted, tuple(k for k in fields if drops[k]))
