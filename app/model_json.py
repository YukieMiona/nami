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
    dropped: int = 0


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


def _read(text: str, null_non_finite: bool) -> Any | Refused:
    try:
        if null_non_finite:
            return json.loads(text)
        return json.loads(text, parse_float=_finite_float, parse_constant=_no_constant)
    except _NotFinite:
        return Refused("not_finite")
    except (ValueError, RecursionError):
        # ValueError covers JSONDecodeError and an integer with more digits than Python reads.
        return Refused("not_json")


def parse_value(raw: Any, *, null_non_finite: bool = False) -> Any | Refused:
    """The JSON value of a model answer.

    A Markdown code fence is removed. When the whole text is not JSON, the outermost `{...}` or
    `[...]` span is read, so JSON in prose is found. The span whose opening bracket comes first is
    tried first: a list of objects in prose is read as the list, not as its first object.
    With `null_non_finite`, a number that is not finite becomes None and the answer is not refused:
    for a caller that checks each value and drops only the bad one (`world_time.clean_note`).
    """
    if not isinstance(raw, str) or not raw.strip():
        return Refused("empty")
    text = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    value = _read(text, null_non_finite)
    if isinstance(value, Refused) and value.reason == "not_json":
        spans = sorted(
            (start, end)
            for opener, closer in ("{}", "[]")
            if (start := text.find(opener)) != -1 and (end := text.rfind(closer)) > start
        )
        for start, end in spans:
            value = _read(text[start : end + 1], null_non_finite)
            if not (isinstance(value, Refused) and value.reason == "not_json"):
                break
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


def memory_text(item: dict) -> str:
    text = item.get("text") or item.get("fact") or item.get("memory") or item.get("content")
    return text if isinstance(text, str) else ""


def parse_extraction(raw: Any) -> Extraction | Refused:
    """Check the whole answer before the first write. A bare list is the older format for facts."""
    data = parse_value(raw, null_non_finite=True)
    if isinstance(data, Refused):
        return data
    if isinstance(data, list):
        data = {"memories": data}
    fields = ("memories", "slangs", "thoughts")
    if not isinstance(data, dict) or (data and not any(k in data for k in fields)):
        return Refused("extraction")
    if any(k in data and not isinstance(data[k], list) for k in fields):
        return Refused("expected_list")
    facts, terms, thoughts = (data.get(k, []) for k in fields)
    total = len(facts) + len(terms) + len(thoughts)
    restricted = 0
    memories: list[str | dict] = []
    notes: list[dict] = []
    for group, kept in ((facts, memories), (thoughts, notes)):
        for item in group:
            if group is facts and isinstance(item, str) and item.strip():
                memories.append(item)
                continue
            if not isinstance(item, dict) or not memory_text(item).strip():
                continue
            privacy = item.get("privacy", "public")
            if not isinstance(privacy, str) or privacy.strip().lower() not in ("public", "avoid", "private"):
                # A duplicate inherits avoid. A malformed tag must never make a fact public.
                item["privacy"] = "avoid"
                restricted += 1
            kept.append(item)
    slangs = []
    for term in terms:
        if isinstance(term, dict) and all(isinstance(term.get(k), str) and term[k].strip() for k in ("term", "meaning")):
            slangs.append((term["term"].strip(), term["meaning"].strip()))
    count = len(memories) + len(slangs) + len(notes)
    if total and not count:
        return Refused("no_usable_items", total)
    return Extraction(memories, slangs, notes, total - count, restricted)


def _number(value: Any, low: float, high: float) -> bool:
    # Compare before converting: even a finite JSON integer can overflow float().
    return type(value) in (int, float) and low <= value <= high


def _clock(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value))


def week_blocks(data: dict, day: str) -> list[list[str]] | Refused:
    """Read a required date. Only an end time can be 24:00."""
    entry = get_object(get_object(data, "days"), day)
    blocks = get_list(entry, "blocks")
    if not entry or not blocks or not _number(entry.get("base"), -1, 1):
        return Refused("day")
    usable = []
    for block in blocks:
        if not isinstance(block, list) or len(block) != 3:
            continue
        start, end, label = block
        if not _clock(start) or not (_clock(end) or end == "24:00") or start >= end:
            continue
        if isinstance(label, str) and label.strip():
            usable.append(block)
    return usable or Refused("blocks")


def day_slots(data: dict) -> list[dict] | Refused:
    """Return each half hour once, in time order, with the fields the planner saves."""
    slots = get_list(data, "slots")
    if not slots or len(slots) < 40:
        return Refused("slots")
    indexed = {s["s"]: s for s in slots if isinstance(s, dict) and type(s.get("s")) is int}
    ordered = []
    missing = 0
    for index in range(48):
        slot = indexed.get(index, slots[index] if index < len(slots) else None)
        label = slot.get("t") if isinstance(slot, dict) else None
        flag = slot.get("i") if isinstance(slot, dict) else None
        if not isinstance(label, str) or not label.strip():
            missing += 1
            label = "日常"
        if not isinstance(flag, bool):
            flag = not (isinstance(flag, str) and flag.strip().lower() == "false")
        ordered.append({"s": index, "t": label, "i": flag})
    return Refused("activity") if missing > 24 else ordered


def mood_values(data: dict) -> tuple[float, list[dict]] | Refused:
    """Keep the original events for storage, including the older slot and hour forms."""
    events = get_list(data, "events")
    if events is None or not _number(data.get("baseline"), -1, 1):
        return Refused("expected finite baseline and events")
    usable = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("desc", ""), str):
            continue
        if not _number(event.get("weight", event.get("w")), -0.5, 0.5):
            continue
        if "time" in event:
            valid = _clock(event["time"])
        elif "slot" in event:
            valid = type(event["slot"]) is int and 0 <= event["slot"] < 48
        else:
            valid = _number(event.get("t"), 0, 24) and event["t"] < 24
        if valid:
            usable.append(event)
    if events and not usable:
        return Refused("events")
    return float(data["baseline"]), usable
