"""She tells the owners about a bug that she found.

When she thinks that a thing is a bug (in her world, her phone, her tools or her replies),
she can tell the owner directly. This module is the action `report_bug` on the reply path:
a short text in her words, the place, and what she expected. It sends a direct message to
each ID in OWNER_IDS and keeps each sent report in the store (`STORE_KIND`). The host job
`ops/error_issues.py` then posts it as a GitHub issue with the label `from-nami` after its
own privacy filter, when `.env` names a repository for it (ERROR_ISSUES_REPO).

- Only with REPORT_BUG_ENABLED. Any member can be the cause: she reports on her own.
- `main` gives the sender at the start (`configure`). Without a sender or without an owner,
  the report is refused, so she does not think that it went out.
- The arguments are model output (AGENTS.md rule 4): a value that is not a text, an empty
  text or a text that is too long is refused with a reason that she can act on.
- A text with a muted name, with a name of a member who used /forgetme, or with a link, an @name or a long
  number is refused.
- At most REPORTS_PER_DAY reports in 24 hours, and a report with the same place and the
  same text (without case, spaces and marks) in 24 hours is refused. Both write a log line.
  The count reads the reports in the store, so a restart does not start it again. A report
  that runs at the same time and is not saved yet is in `_PENDING`.
- The store has one row for the reports: plans kind `STORE_KIND`, key `STORE_KEY`, a JSON
  list in `payload`. Each item has `id`, `ts`, `place`, `what`, `expected`, `chat` ("group",
  "private" or "none"; not the chat ID) and `turn`. Reports older than KEEP_SECONDS, and
  more than KEEP_REPORTS, are removed when a report is added. Nothing reads the row into a
  prompt; only the host job reads it.
- The message is not added to the chat history: it is a fixed frame from the locale
  catalogs around her report, not a line that she said in the private chat. In the history,
  her next reply to the owner would read it as a thing that she said in the conversation.
- A refusal is a `Refusal` whose text starts with NOT_REPORTED, so her text of that round is not
  sent as the reply (`tools.answer_with_tools`).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from .access import is_group_chat
from .events import log_event
from .i18n import get_chat_locale, t
from .names import names_in_text
from .refusal import Refusal
from .trace import text as trace_text
from .trace import trace, turn_id

log = logging.getLogger(__name__)

NOT_REPORTED = "Not reported"
PLACES = ("world", "phone", "tool", "reply", "other")
WHAT_CHARS = 300
EXPECTED_CHARS = 200
REPORTS_PER_DAY = 3
DAY_SECONDS = 86400
#: The plans row of the sent reports (read by `ops/error_issues.py`; keep the two names the same).
STORE_KIND = "bug_report"
STORE_KEY = "sent"
#: A report stays in the row for 7 days (the host job runs each 30 minutes), and the row keeps at most 30.
KEEP_SECONDS = 7 * DAY_SECONDS
KEEP_REPORTS = 30
#: What the host job does not post, so she writes the report without it (the patterns of `ops/error_issues.py`; a test
#: compares them). A link in a direct message of the bot to the owner could also be the wish of a member.
URL = re.compile(r"[a-z][a-z0-9+.-]*://|\bwww\.|\bt\.me/|\b[\w-]+\.[a-z]{2,}/\w|\b[\w-]+\.(?:com|net|org|io|me|cn|jp|tw|hk|ru|co|page|dev|app|xyz|top|info)\b",
                 re.IGNORECASE)
MENTION = re.compile(r"@\w")
DIGITS = re.compile(r"\d(?:[ -]?\d){5,}")

REPORT_BUG = {
    "type": "function",
    "function": {
        "name": "report_bug",
        "description": (
            "Tell the owner about a bug: a thing in your world, your phone, your tools or your replies that "
            "does not work as it should. Use it only for a fault of the program, not for a feeling or a wish. "
            "The owner gets a private message with your report. Write no names of people and no chat text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "enum": list(PLACES), "description": "Where the bug is."},
                "what": {
                    "type": "string",
                    "description": f"What went wrong, in your words, at most {WHAT_CHARS} characters.",
                },
                "expected": {
                    "type": "string",
                    "description": f"What you expected instead, at most {EXPECTED_CHARS} characters.",
                },
            },
            "required": ["place", "what", "expected"],
        },
    },
}

# Sends one message to one private chat: `await sender(chat_id, text) -> bool`. Set by `configure`.
Sender = Callable[[int, str], Awaitable[bool]]
_SENDER: Sender | None = None
# The reports of this process that are not in the store yet: (time.time(), place, the key of `what`).
_PENDING: list[tuple[float, str, str]] = []
# A successful save moves a report out of _PENDING. Readers that were waiting still need to count it.
_SAVES = 0


def configure(sender: Sender | None) -> None:
    """Set the sender for the direct messages (`main` at the start; None removes it)."""
    global _SENDER
    _SENDER = sender


def reset() -> None:
    """Forget the reports that are not saved yet (for a test). The saved reports stay in the store."""
    _PENDING.clear()


def _items(row: dict | None) -> list[dict]:
    """The reports of the plans row; [] when there is none or it cannot be read."""
    try:
        items = json.loads((row or {}).get("payload") or "[]")
    except ValueError:
        return []
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def saved(store: Any) -> list[dict]:
    """The reports in the store, oldest first. A store error goes to the caller."""
    return _items(store.plans.get(STORE_KIND, STORE_KEY))


def _save(store: Any, item: dict, now: float) -> None:
    """Add one report to the row, and remove the old ones. It runs on the worker of the store, so two
    calls do not mix their reads and writes."""
    keep = [old for old in saved(store) if isinstance(old.get("ts"), (int, float)) and now - old["ts"] < KEEP_SECONDS]
    keep = [*keep, item][-KEEP_REPORTS:]
    store.plans.put(STORE_KIND, STORE_KEY, status="active", payload=json.dumps(keep, ensure_ascii=False), now=now)


def _chat_kind(chat_id: Any) -> str:
    if isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id:
        return "group" if is_group_chat(chat_id) else "private"
    return "none"


def bot_sender(bot: Any) -> Sender:
    """A sender that sends with an aiogram `Bot`. A failed send gives False and a WARN line."""
    from .tg_errors import TELEGRAM_ERRORS

    async def send(chat_id: int, text: str) -> bool:
        try:
            await bot.send_message(chat_id, text)
        except TELEGRAM_ERRORS as exc:
            log.warning("Bug report not delivered owner=%s error=%s", chat_id, type(exc).__name__)
            return False
        return True

    return send


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def _one_line(value: Any) -> str | None:
    """`value` on one line, or None when it is not a text."""
    if not isinstance(value, str):
        return None
    return " ".join(value.split())


def check(settings: Any, args: dict[str, Any]) -> tuple[Refusal | None, str, str, str]:
    """(refusal, place, what, expected). The refusal is None when the arguments are good."""
    place = _one_line(args.get("place"))
    place = place.casefold() if place is not None else None
    if place not in PLACES:
        return Refusal(f"{NOT_REPORTED}: `place` must be one of {', '.join(PLACES)}."), "", "", ""
    what = _one_line(args.get("what"))
    expected = _one_line(args.get("expected"))
    for name, value, limit in (("what", what, WHAT_CHARS), ("expected", expected, EXPECTED_CHARS)):
        if not value:
            return Refusal(f"{NOT_REPORTED}: `{name}` must be a text that is not empty."), "", "", ""
        if len(value) > limit:
            return Refusal(f"{NOT_REPORTED}: `{name}` is longer than {limit} characters. Make it shorter."), "", "", ""
    low = f"{what}\n{expected}".casefold()
    if any(str(name).casefold() in low for name in getattr(settings, "muted_names", ()) or () if name):
        return Refusal(f"{NOT_REPORTED}: the report has a name that you do not say. Write it without the name."), "", "", ""
    if URL.search(low) or MENTION.search(low) or DIGITS.search(low):
        return Refusal(f"{NOT_REPORTED}: the report has a link, an @name or a long number. Write it without them."), "", "", ""
    return None, place, what, expected


async def report_bug(ctx: Any, args: dict[str, Any], *, now: float | None = None) -> str | Refusal:
    """Run the action for a `tools.ToolContext`. Never raises; the result is plain text, or a `Refusal`."""
    global _SAVES
    settings = ctx.settings
    owners = sorted(int(owner) for owner in getattr(settings, "owner_ids", ()) or () if int(owner) > 0)
    sender = _SENDER
    if not owners or sender is None:
        log.warning("Bug report refused reason=%s", "no_owner" if not owners else "no_sender")
        return Refusal(f"{NOT_REPORTED}: there is no owner to tell right now.")
    refusal, place, what, expected = check(settings, args)
    if refusal:
        log_event(log, "Bug report refused reason=arguments chat=%s", ctx.chat_id)
        return refusal
    store = ctx.store
    runner = getattr(store, "run", None)

    async def call(fn: Callable[..., Any], *fargs: Any, **kwargs: Any) -> Any:
        return fn(*fargs, **kwargs) if runner is None else await runner(fn, *fargs, **kwargs)

    try:
        if store is None:
            raise RuntimeError("no store")
        revision = _SAVES
        earlier = await call(saved, store)
        # A /forgetme can land while the names are read: then this report is not checked with all names.
        changes = store.forgetme.changes
        names = await call(store.forgetme.names, shared=True)
        if revision != _SAVES:
            # Another chat finished a save during the reads. Read the single row again without a wait.
            earlier = saved(store)
        if store.forgetme.changes != changes:
            raise RuntimeError("the names changed")
    except (sqlite3.Error, RuntimeError) as exc:
        # Without the names, a report about a /forgetme member cannot be found; without the saved
        # reports, the limit cannot be counted: not sent.
        log.warning("Bug report refused reason=store_unavailable error=%s", type(exc).__name__)
        return Refusal(f"{NOT_REPORTED}: the report could not be checked right now. Try again later.")
    if names_in_text(f"{what}\n{expected}", names):
        log_event(log, "Bug report refused reason=forgotten_name chat=%s", ctx.chat_id)
        return Refusal(f"{NOT_REPORTED}: the report names a person. Write it without names.")
    stamp = time.time() if now is None else now
    # No wait from here to the reservation: a second call that runs at the same time sees this report.
    # A committed row can still be pending until the store worker returns. Count each report once.
    recent = {(where, text_key) for ts, where, text_key in _PENDING if stamp - ts < DAY_SECONDS}
    recent.update(
        (str(item.get("place")), _key(str(item.get("what") or "")))
        for item in earlier
        if isinstance(item.get("ts"), (int, float)) and not isinstance(item.get("ts"), bool)
        and 0 <= stamp - item["ts"] < DAY_SECONDS
    )
    key = _key(what)
    if (place, key) in recent:
        log_event(log, "Bug report refused reason=duplicate place=%s", place)
        return Refusal(f"{NOT_REPORTED}: you reported this already in the last 24 hours. The owner has it.")
    if len(recent) >= REPORTS_PER_DAY:
        log_event(log, "Bug report refused reason=limit place=%s reports=%d", place, len(recent))
        return Refusal(f"{NOT_REPORTED}: you sent {REPORTS_PER_DAY} reports in the last 24 hours. Wait before the next one.")
    row = (stamp, place, key)
    _PENDING.append(row)
    trace("tools", "report_bug", place=place, report=trace_text(what), expected=trace_text(expected))
    turn = turn_id() or "-"
    delivered = 0
    for owner in owners:
        locale = get_chat_locale(store, owner)
        text = t("report_bug_dm", locale=locale, place=place, what=what, expected=expected,
                 chat=ctx.chat_id, turn=turn)
        if await sender(owner, text):
            delivered += 1
    if not delivered:
        # A report that reached no owner uses no place in the limit.
        if row in _PENDING:
            _PENDING.remove(row)
        log.warning("Bug report not sent place=%s owners=%d", place, len(owners))
        return Refusal(f"{NOT_REPORTED}: the message could not be sent right now.")
    log_event(log, "Bug report sent place=%s owners=%d chars=%d", place, delivered, len(what) + len(expected))
    item = {"id": uuid.uuid4().hex[:12], "ts": int(stamp), "place": place, "what": what, "expected": expected,
            "chat": _chat_kind(ctx.chat_id), "turn": turn if turn != "-" else ""}
    try:
        if store.forgetme.changes != changes and names_in_text(f"{what}\n{expected}", store.forgetme.names(shared=True)):
            # A /forgetme while the message went out: the owner has it, and no new row names the member.
            log_event(log, "Bug report not kept place=%s reason=forgotten_name", place)
        else:
            await call(_save, store, item, stamp)
            _SAVES += 1
            log_event(log, "Bug report kept place=%s id=%s", place, item["id"])
    except sqlite3.Error as exc:
        # The owners have the message; only the limit after a restart and the issue are lost.
        log.warning("Bug report not kept place=%s error=%s", place, type(exc).__name__)
    finally:
        if row in _PENDING:
            _PENDING.remove(row)
    return "Reported. The owner got your report in a private message."
