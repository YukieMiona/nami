"""The newest turns and why each one ended, for the page Activity of the control app.

A ring in memory of the last MAX_TURNS turn summaries. `app/trace.py` fills it: `trace.turn()` opens
and closes an entry, each `trace()` line of a decision adds a step, and a log line of the level ERROR
inside a turn marks it. It works with any `DEBUG_TOPICS`. A restart empties it.

A summary has IDs, times, counts and short names from the code only: no chat text, no display name,
no prompt. Each name of a step must be a stable ID of the code (`[a-z][a-z0-9_]*`, at most
LABEL_CHARS characters); another value becomes `other`. A value that `trace.text()` marked never
reaches this module as text.

Kinds of turns (`kind` of the summary):
- `reply`: a reply that a member asked for (a gate decision with `direct=True`).
- `join`: she joins a talk that nobody asked her into.
- `own`: her own first message (the proactive worker).
- `follow_up`: a second line in a private chat of an owner.

A proactive tick looks at each chat. Only a chat where a gate opened, or that has an outcome,
gives a summary; a chat where a gate stopped her gives none (a tick runs each minute).

Outcomes: `sent`, `passed` (she chose not to speak), `dropped` (a gate or a guard did not let it
out), `waited` (the turns went back and get a later turn), `failed` (an error), `unknown`.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

MAX_TURNS = 200
#: The steps that one summary keeps; a longer turn keeps its first steps and counts the others.
MAX_STEPS = 48
LABEL_CHARS = 48
#: The turn kinds of `trace.turn()` that give a summary. Planner ticks, visits and hobbies do not.
KINDS = frozenset({"reply", "proactive"})
OUTCOMES = ("sent", "passed", "dropped", "waited", "failed", "unknown")

_LABEL = re.compile(r"[a-z][a-z0-9_]*")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*")
_VERDICTS = frozenset({"go", "drop", "wait", "change"})
#: The rules of a guard that mean "she chose not to speak".
_PASS_RULES = frozenset({"pass", "asleep_pass"})
#: The `record` rules: the outcome of each (`ReplyExit` in `app/handlers/record.py`).
_RECORD_OUTCOMES = {
    "sent": "sent", "streamed_only": "sent", "reaction_only": "sent", "llm_error_after_stream": "sent",
    "cancelled_during_send": "sent", "cancelled_after_stream": "sent",
    "cancelled_restored": "waited", "late_line": "waited",
    "cancelled_dropped": "dropped", "empty_join": "dropped", "moved_on": "dropped",
    "nothing_delivered": "failed", "model_error_join": "failed", "guard_unknown": "failed",
}
#: The `reason` of a proactive `discarded` line: a fixed text of the code, as a rule.
_DISCARD_RULES = {
    "empty after the parse": "empty",
    "the chat moved on": "moved_on",
    "same topic as a recent line": "same_topic",
    "her lines of the last 24 hours cannot be read": "unchecked",
    "repeats her message of the last 24 hours": "repeated",
    "repeats one of her last lines": "repeated",
}


def label(value: Any) -> str:
    """`value` when it is a stable ID of the code, else `other`. Never chat text."""
    if isinstance(value, str) and len(value) <= LABEL_CHARS and _LABEL.fullmatch(value):
        return value
    return "other"


def _model(value: Any) -> str:
    if isinstance(value, str) and len(value) <= 64 and _MODEL.fullmatch(value):
        return value
    return ""


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(slots=True)
class _Open:
    """A turn that runs: its steps so far, and the facts that its summary needs."""

    id: str
    kind: str
    chat: int | None
    started: float
    ticks: float
    # (chat, stage, verdict, rule, ms since the start). The chat splits a proactive tick.
    steps: list[tuple[int | None, str, str, str, int]] = field(default_factory=list)
    more: int = 0
    model: str = ""
    bubbles: int | None = None
    direct: bool | None = None
    failed: bool = False
    # The chats of a proactive tick that had an ERROR line: the chat of the step before the line.
    failed_chats: set[int | None] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Summary:
    id: str
    kind: str
    chat: int | None
    started: float
    ended: float
    outcome: str
    rule: str
    model: str
    bubbles: int | None
    steps: tuple[tuple[str, str, str, int], ...]
    more: int

    def view(self, *, with_steps: bool) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id, "kind": self.kind, "chat": self.chat, "started": round(self.started, 3),
            "ended": round(self.ended, 3), "ms": max(0, int((self.ended - self.started) * 1000)),
            "outcome": self.outcome, "rule": self.rule, "model": self.model, "bubbles": self.bubbles,
        }
        if with_steps:
            data["steps"] = [{"stage": s, "verdict": v, "rule": r, "ms": ms} for s, v, r, ms in self.steps]
            data["more_steps"] = self.more
        return data


_lock = threading.Lock()
_ring: deque[Summary] = deque(maxlen=MAX_TURNS)
_open: dict[str, _Open] = {}


def begin(turn: str, kind: str, chat: int | None = None) -> None:
    """Open the summary of `turn` (from `trace.turn()`). A kind that is not in KINDS gives none."""
    if kind not in KINDS:
        return
    with _lock:
        # A turn always closes in `trace.turn()`; the limit is for a bug there only.
        if len(_open) >= MAX_TURNS:
            _open.pop(next(iter(_open)))
        _open[turn] = _Open(turn, kind, _int(chat), time.time(), time.monotonic())


def _add(entry: _Open, chat: Any, stage: str, verdict: str, rule: str) -> None:
    if len(entry.steps) >= MAX_STEPS:
        entry.more += 1
        return
    ms = int((time.monotonic() - entry.ticks) * 1000)
    entry.steps.append((_int(chat), stage, verdict, rule, ms))


def observe(turn: str, topic: str, what: str, values: dict[str, Any]) -> None:
    """One `trace()` line of the turn `turn`: a step when it is a decision. Other lines: nothing."""
    if not turn:
        return
    with _lock:
        entry = _open.get(turn)
        if entry is None:
            return
        chat = values.get("chat")
        if entry.chat is None and entry.kind == "reply":
            entry.chat = _int(chat)
        if "stage" in values and "verdict" in values and "rule" in values:
            stage, verdict, rule = label(values["stage"]), label(values["verdict"]), label(values["rule"])
            if verdict not in _VERDICTS:
                verdict = "other"
            _add(entry, chat, stage, verdict, rule)
            if stage == "gate" and isinstance(values.get("direct"), bool) and entry.direct is None:
                entry.direct = values["direct"]
            if stage == "model" and "model" in values:
                entry.model = _model(values["model"]) or entry.model
            if stage == "record":
                delivered = _int(values.get("delivered"))
                if delivered is not None:
                    entry.bubbles = delivered
            return
        if topic != "proactive":
            return
        if what == "Gate stopped":
            _add(entry, chat, "gate", "drop", label(values.get("gate")))
        elif what == "Gate open":
            _add(entry, chat, "gate", "go", "open")
        elif what == "discarded":
            reason = values.get("reason")
            _add(entry, chat, "guards", "drop", _DISCARD_RULES.get(reason, "discarded") if isinstance(reason, str) else "discarded")
        elif what == "outcome":
            outcome = label(values.get("outcome"))
            verdict = "go" if outcome.endswith("sent") else "drop"
            _add(entry, chat, "outcome", verdict, outcome)


def error(turn: str) -> None:
    """A log line of the level ERROR was written inside `turn`."""
    if not turn:
        return
    with _lock:
        entry = _open.get(turn)
        if entry is not None:
            entry.failed = True
            # A tick looks at the chats one after the other: the error belongs to the chat of its last step.
            entry.failed_chats.add(entry.steps[-1][0] if entry.steps else None)


def _reply_end(entry: _Open, steps: list[tuple[str, str, str, int]], cancelled: bool) -> tuple[str, str]:
    """The outcome and the rule of a reply turn from its steps."""
    record = next((s for s in reversed(steps) if s[0] == "record"), None)
    if record is not None:
        rule = record[2]
        if rule == "silence":
            # The guard that chose the silence says why: a pass of hers, or a guard of the code.
            guard = next((s for s in reversed(steps) if s[0] == "guards" and s[1] == "drop"), None)
            why = guard[2] if guard else rule
            return ("passed" if why in _PASS_RULES else "dropped"), why
        return _RECORD_OUTCOMES.get(rule, "failed" if entry.failed else "unknown"), rule
    if entry.failed:
        return "failed", "error"
    stop = next((s for s in reversed(steps) if s[1] in ("drop", "wait")), None)
    if stop is not None:
        return ("waited" if stop[1] == "wait" else "dropped"), stop[2]
    return "unknown", "cancelled" if cancelled else (steps[-1][2] if steps else "none")


def _proactive_end(steps: list[tuple[str, str, str, int]], failed: bool) -> tuple[str, str, str]:
    """The kind, the outcome and the rule of the part of a proactive tick for one chat. `failed`: an ERROR
    line came while the tick was at this chat. `follow_up_closed` (the closure check said the talk ended)
    is `passed`: she chose not to add a line."""
    outcome = next((s[2] for s in reversed(steps) if s[0] == "outcome"), "")
    kind = "follow_up" if outcome.startswith("follow_up") else "own"
    word = outcome.removeprefix("follow_up_")
    if word == "sent":
        return kind, "sent", outcome
    if word == "passed":
        return kind, "passed", "pass"
    if word == "closed":
        return kind, "passed", outcome
    if word in ("failed", "send_failed"):
        return kind, "failed", outcome
    if outcome:
        guard = next((s[2] for s in reversed(steps) if s[0] == "guards"), "")
        return kind, "dropped", guard or outcome
    if failed:
        return kind, "failed", "error"
    return kind, "unknown", steps[-1][2] if steps else "none"


def end(turn: str, *, failed: bool = False, cancelled: bool = False) -> None:
    """Close the summary of `turn` (the end of `trace.turn()`), and put it in the ring.

    `failed`: an exception left the turn. `cancelled`: the task of the turn was cancelled. A turn
    with no step (a flush that found nothing to answer, a tick where no gate opened) is not kept.
    """
    if not turn:
        return
    with _lock:
        entry = _open.pop(turn, None)
    if entry is None:
        return
    entry.failed = entry.failed or failed
    ended = time.time()
    if entry.kind == "reply":
        steps = [(s, v, r, ms) for _c, s, v, r, ms in entry.steps]
        if not steps:
            return
        outcome, rule = _reply_end(entry, steps, cancelled)
        kind = "join" if entry.direct is False else "reply"
        parts = [(turn, kind, entry.chat, outcome, rule, steps)]
    else:
        chats: dict[int | None, list[tuple[str, str, str, int]]] = {}
        for chat, s, v, r, ms in entry.steps:
            chats.setdefault(chat, []).append((s, v, r, ms))
        kept = {c: steps for c, steps in chats.items()
                if any(s[0] == "outcome" or (s[0] == "gate" and s[1] == "go") for s in steps)}
        parts = []
        for n, (chat, steps) in enumerate(kept.items()):
            kind, outcome, rule = _proactive_end(steps, failed or chat in entry.failed_chats)
            parts.append((turn if n == 0 else f"{turn}-{n + 1}", kind, chat, outcome, rule, steps))
    with _lock:
        for part_id, kind, chat, outcome, rule, steps in parts:
            _ring.append(Summary(
                part_id, kind, chat, entry.started, ended, outcome, rule, entry.model,
                entry.bubbles if kind in ("reply", "join") else None, tuple(steps), entry.more,
            ))


def turns(chat: int | None = None) -> list[dict[str, Any]]:
    """The summaries, newest first, with no steps. `chat`: only the turns of that chat."""
    with _lock:
        items = list(_ring)
    return [s.view(with_steps=False) for s in reversed(items) if chat is None or s.chat == chat]


def find(turn: str) -> dict[str, Any] | None:
    """One summary with its steps, or None."""
    with _lock:
        found = next((s for s in _ring if s.id == turn), None)
    return None if found is None else found.view(with_steps=True)


def reset() -> None:
    """Empty the ring and forget the open turns (for tests)."""
    with _lock:
        _ring.clear()
        _open.clear()
