"""The decisions of the reply path, written as debug lines.

The reply path (`core._flush`, `compose.compose_reply`, `stream.send_segments`) is
being rebuilt as named stages. Each stage makes a decision: the reply goes on,
it stops, it waits, or a part of it is changed. A `Decision` holds that
decision with the rule that made it and the values that the rule used, and
`note()` writes it to the debug log (topic `reply`, `app/trace.py`).

A line has this form::

    [reply] gates passed chat=-100123 stage=gate verdict=go rule=rate_window direct=True ... bubble_cap=1

`stage`, `verdict` and `rule` come after `chat=`; the values of the decision
follow in their order. The text before `chat=` (`what`) is the text of the
line from before the stages: tests and the operator search for it.

Stages, in the order of the path. A stage can write at more than one point:
- `intake`: a Telegram update becomes a turn, or is dropped.
- `admit`: she joins a talk, waits, or does not join.
- `batch`: the turns that are answered together.
- `gate`: cooldowns, hourly limits, rate windows, the daily cost; the bubble limit. After the
  model call of a join: whether the chat moved on (`rule=moved_on`).
- `context`: the memories, the history and the other lines of the prompt.
- `prompt`: the messages to the model.
- `model`: the answer of the model, or its error.
- `guards`, part 1 (`guards: the answer`): silence, plan lines, before the parse.
- `parse`: the bubbles, the emotion, the quote marks.
- `guards`, part 2 (`guards: the bubbles`): repeats of her own lines and echoes, after the parse.
- `anchor`: the message that each bubble quotes.
- `guards`, part 3 (`guards: empty answer`): an answer with no bubble and no emotion, after
  the reaction. The line for an empty answer to a join is here (`stage=guards
  rule=empty_join`; before, it was `stage=parse`).
- `limit`: the bubbles that the limit cuts. Then `anchor` again, for the first bubble.
- `send`: each bubble that Telegram accepted, or did not accept.
- `record` (`record: the reply`): one line for each exit of `_flush` after the model call,
  and for a cancel (from the done callback of the task): whether the reply is booked
  (`ChatState.note_reply`), with the counts of the bubbles. The INFO line `Reply sent` is
  written before the send, not in this stage.

Verdicts:
- `go`: the reply continues.
- `drop`: the reply, or a part of it, is not sent.
- `wait`: the turns are put back and tried again later.
- `change`: the reply continues with a change (a cut, a fallback line).

`rule` is a short stable ID in snake_case, for example `cooldown`,
`hourly_limit`, `rate_window`, `daily_cost`, `bubble_limit`. A value that can
be chat text must be given through `trace.text()` by the caller. This module
writes no INFO line, and `note()` never raises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..reply_parse import normalize_emotion
from ..trace import trace

TOPIC = "reply"
STAGES = (
    "intake", "admit", "batch", "gate", "context", "prompt", "model",
    "guards", "parse", "anchor", "limit", "send", "record",
)
VERDICTS = ("go", "drop", "wait", "change")


@dataclass(frozen=True)
class Decision:
    """One decision of a stage: what it decided, by which rule, and with which values."""

    stage: str
    verdict: str
    rule: str
    what: str
    values: dict[str, Any] = field(default_factory=dict)


def mood(emotion: str | None) -> str:
    """The emotion of a reply as a value of a decision: its mood ID, `other`, or "" for none.

    `parse_reply_bubbles` keeps the raw text of a `[[表情: ...]]` directive when it names no mood, and
    that text can be any words of the model. A decision goes to the flight recorder with any topic,
and a dump of the recorder goes to `errors.log`, so the text must not be a value.
    """
    return normalize_emotion(emotion) or ("other" if emotion else "")


def note(decision: Decision, *, chat_id: int) -> None:
    """Write `decision` as one debug line of the topic `reply`. Never raises.

    It runs also when the topic is off: then `trace` writes no line, and the decision goes only to
    the flight recorder and to the steps of the page Activity. The values are counts, flags
    and `trace.text()` marks, so a call costs some microseconds.
    """
    head: dict[str, Any] = {
        "chat": chat_id, "stage": decision.stage, "verdict": decision.verdict, "rule": decision.rule,
    }
    try:
        values = dict(decision.values or {})
    except (TypeError, ValueError):
        # Values that are not a mapping: the line has the decision without them.
        values = {}
    for key, value in values.items():
        # The keys of the head stay first and are not replaced; `topic` and `what` are the
        # names of the parameters of `trace`, so a value with such a name would raise there.
        if isinstance(key, str) and key not in head and key not in ("topic", "what"):
            head[key] = value
    trace(TOPIC, decision.what, **head)
