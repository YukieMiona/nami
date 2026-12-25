"""The prompt builder: the messages of a reply are made in one place.

`build` takes her state for the reply (`ReplyState`: the `HerState` of `her_state.build` and the lines
that only a reply has), the other blocks of the reply (`ReplyParts`) and the settings. It gives the
messages for the model (`Built`).

A reply has one system message. Its sections, in their order (`SECTIONS`), go from the
sections that change least to the sections that change on each turn. The model endpoint reuses a
cached prefix only when the start of a request is the same as the start of an earlier request:

1. the same in each chat: `persona`, `guidance`, `muted`, then the fixed rules `tools` (the notes of
   the offered tools) and `other_chats` (the rules about her other chats), each under an English heading.
   The cache breakpoint of the reply model is after `persona`, `guidance` and `muted`
   (`SystemPrompt.stable_chars`).
2. the same in each turn of one chat until a member or the owner changes them: `identity` (her title
   in this group), `taboos`, `style`, `summaries`, `roster`.
3. new on each turn: `celebrations` and `memories` (from the recall for the message), `state` (the
   lines of `ReplyState.text`), `mood_tint`, and `scene` (the time and the chat).

Then the history and the user turn. `Built.sizes` has the characters of each section.

- `build` reads no store and calls no model. It writes only DEBUG lines (`trace`).
- The reads stay with the caller (`compose.read_context`) and with `her_state.build`, and so do their
  error handling and their log lines. A block that was not available comes here as an empty text or an
  empty tuple, and the messages have the other blocks.
- The caller chooses the tools (`tools.tool_specs`). `build` puts their notes in the section `tools`.

`build_own` gives the 2 messages of a message that she starts herself: the modes
`first_message` and `follow_up` (`OWN_MODES`). Its system message has the sections of the system
prompt and then the section `mode_rules` (the fixed rules of the mode, `MODE_RULES`). The user turn is the task of the
mode; the caller makes it.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .access import is_private_chat
from .her_snapshot import HerState
from .i18n import current_locale
from .i18n import t as i18n_t
from .link_digest import digest_note_in
from .persona import (
    build_system_prompt,
    format_transcript,
    normalize_chat_messages,
    tail_ref_maps,
)
from .quotes import Quote, build_user_message
from .system_prompt import SystemPrompt, join_system_prompt
from .textutil import render_summaries
from .tools import TOOLS_SECTION, tool_notes
from .trace import PROMPT_CHARS, digest, trace, tracing
from .trace import text as trace_text

# Bounded window of recent messages indexed with #k) prefix for cross-batch references.
# Enables referencing older dialogue turns outside current arrival batch.
HISTORY_INDEX_TAIL = 12

# The sections of the system message of a reply, in their order. A section with no text is left out.
# The groups go from the sections that change least to the sections that change on each turn, so that
# 2 requests share the longest start: the same in each chat, the same in one chat, new on each turn.
SECTIONS = (
    "persona", "guidance", "muted", TOOLS_SECTION, "other_chats",
    "identity", "taboos", "summaries", "roster",
    "celebrations", "memories", "state", "mood_tint", "scene",
)
# The headings of the 2 sections that once were system messages of their own. Model-only: English.
TOOLS_HEADING = "[Your tools]"
OTHER_CHATS_HEADING = "[Your other chats]"


# A message that she starts herself has no lookup tools (2026-11-11: she said that she
# "had a look" at a link that she never opened).
NO_LOOKUP_NOTE = (
    "In this message you cannot look anything up and you cannot open a link. Do not say that you "
    "opened, read, watched or checked a link, a page or a file that someone posted in the chat, unless "
    "the chat lines or your own record below show that you did. For such a link you know only its title "
    "or what the chat said about it. Do not state a fact about a recent event, a result, a ranking, a price or a "
    "version from your own memory: your memory of such things is old. Ask, or say that you are not sure."
)
# The fixed rules of each mode of `build_own`: a message that she starts herself, and the follow-up to
# her own line. The builder adds the rules of the mode; a caller cannot leave them out.
MODE_RULES: dict[str, tuple[str, ...]] = {
    "first_message": (NO_LOOKUP_NOTE,),
    "follow_up": (NO_LOOKUP_NOTE,),
}
OWN_MODES = tuple(MODE_RULES)
# The section of the fixed rules of a mode. It is the last section of the system message of `build_own`.
MODE_RULES_SECTION = "mode_rules"


def _under(text: str, *blocks: str) -> str:
    """`blocks` under `text`, one line break between them, with no space at the 2 ends."""
    return "\n".join([text, *blocks]).strip()


@dataclass(frozen=True)
class ReplyState:
    """Her state for one reply: the facts about her day (`her`) and the lines that only a reply has.

    An empty text is a line that is off, empty or not readable. `drive` is None when the group
    feelings are off or the chat is not a group.
    """

    her: HerState = field(default_factory=HerState)
    vibe: str = ""  # how lively the chat is now (`arousal_tracker.describe_vibe`)
    drive: tuple[str, ...] | None = None  # the group feelings (`her_state.drive_notes`)
    absence: str = ""  # the member she answers came back after days away (`her_state.absence`)
    closeness: str = ""  # the note for the owner's private chat
    inner: str = ""  # the rule about her inner working, for each chat but an owner's private chat

    def text(self) -> str:
        """The state lines of the system prompt, in their order.

        The order: the planner text, the vibe, the group feelings, her open notes, what she did,
        her cup, where she is, what she wants, the absence, the closeness note, the inner-working rule.
        """
        her = self.her
        text = her.now
        if self.vibe:
            text = (text + "\n" + self.vibe).strip() if text else self.vibe
        if self.drive is not None:
            text = _under(text, *self.drive)
        for block in (her.notes, her.did, her.cup, her.where, her.wants, self.absence, self.closeness, self.inner):
            if block:
                text = _under(text, block)
        return text


@dataclass(frozen=True)
class ReplyParts:
    """The blocks of a reply prompt other than her state.

    `chat_title`, `roster`, `memories`, `tone`, `taboos`, `celebrations` and `mood_tint` go
    into the system prompt. `rules` are the system notes about her other chats,
    `summaries` the rows of `store.summaries.latest`, `rows` the history after the trim.
    `around` is the text of her other chats; it goes in front of the user turn. `user_line` is
    the user turn; when it is empty, `build` makes it from `speaker`, `incoming`, `direct`,
    `quote` and `photo_note`. `tools` is the tool specs that the model is offered.
    """

    chat_id: int
    bot_name: str
    chat_title: str
    speaker: str
    direct: bool
    incoming: str = ""
    user_line: str = ""
    quote: Quote | None = None
    photo_note: str = ""
    self_title: str = ""
    tone: str = ""
    taboos: Any = None
    mood_tint: str = ""
    roster: tuple[dict, ...] = ()
    memories: tuple[str, ...] = ()
    celebrations: tuple[str, ...] = ()
    rules: tuple[str, ...] = ()
    summaries: tuple[dict, ...] = ()
    rows: tuple[dict, ...] = ()
    around: tuple[str, ...] = ()
    tools: tuple[dict, ...] = ()


@dataclass(frozen=True)
class Built:
    """The messages to the model: the result of `build`.

    `messages` is the list for the model call, with the tool notes when `tools` is not empty.
    `tools` is the tool specs that the model is offered. `by_mid` and `by_index` map the
    numbers of the history lines (`#<message_id>)` and the older positions) to their rows; the
    `parse` stage of a reply reads them.
    """

    messages: tuple[dict, ...]
    tools: tuple[dict, ...]
    by_mid: dict[int, dict]
    by_index: dict[int, dict]
    # The characters of each section of the system message, in the order of the message, then of
    # `history`, `around` (the text of her other chats) and `user` (the user line). Numbers only.
    sizes: tuple[tuple[str, int], ...] = ()
    # The names that the messages show at the start of a line: the speaker of the user turn, and the
    # sender and the quoted member of each history row. The `parse` stage of a reply removes such a
    # name from the start of a bubble.
    names: tuple[str, ...] = ()


log = logging.getLogger(__name__)

# The budget of each mode, in characters of the messages (tool specs not counted).
# The values are the p95 of `chars` of the debug lines `reply prompt` and `own prompt` from 2026-11-19 to
# 2026-11-21 (with the one system message), plus 20 %: group 15,324, private 12,692 (9 prompts only), first message
# 8,721, follow-up 6,981. Under its budget, nothing in a prompt changes.
MODE_BUDGETS = {
    "reply_private": 15_300,
    "reply_group": 18_400,
    "first_message": 10_500,
    "follow_up": 8_400,
}
# The roster part that a reply over its budget keeps.
ROSTER_KEEP = 6


def _chars(messages: Any) -> int:
    return sum(len(m["content"]) for m in messages if isinstance(m.get("content"), str))


def _drop_one(parts: ReplyParts) -> tuple[ReplyParts, str] | None:
    """One step of the drop order of a reply, or None when nothing more can go:
    the text of her other chats, the oldest summary, the memory with the lowest score, the roster after
    `ROSTER_KEEP` members, the oldest history line. Who she is, the rules, her state and the user turn stay."""
    if parts.around:
        return dataclasses.replace(parts, around=parts.around[1:]), "around"
    if parts.summaries:  # newest first (`store.summaries.latest`): the last one is the oldest
        return dataclasses.replace(parts, summaries=parts.summaries[:-1]), "summaries"
    if parts.memories:  # best first (the recall ranking): the last one has the lowest score
        return dataclasses.replace(parts, memories=parts.memories[:-1]), "memories"
    if len(parts.roster) > ROSTER_KEEP:
        return dataclasses.replace(parts, roster=parts.roster[:ROSTER_KEEP]), "roster"
    if parts.rows:  # oldest first
        return dataclasses.replace(parts, rows=parts.rows[1:]), "history"
    return None


def _note_drops(mode: str, chat_id: int, dropped: list[str], before: int, after: int, budget: int) -> None:
    """One WARN line for a prompt over its budget (numbers and part names only), and a DEBUG line for each part."""
    if not dropped:
        return
    counts = {name: dropped.count(name) for name in dict.fromkeys(dropped)}
    for name, count in counts.items():
        trace("prompt", "part dropped", mode=mode, chat=chat_id, part=name, count=count)
    log.warning(
        "Prompt over its budget mode=%s chat=%s chars=%d budget=%d after=%d dropped=%s",
        mode, chat_id, before, budget, after, ",".join(f"{k}:{v}" for k, v in counts.items()),
    )


def _system_message(system: Any, *, notes: list[str], rules: list[str], summaries: str) -> Any:
    """The one system message of a reply: the parts of the system prompt and the 3 parts of the builder.

    All the parts go in the order of `SECTIONS`. The cache breakpoint is after the stable parts at the
    start: the stable parts are known by name (`SystemPrompt.stable_names`), not by their place. The last round of the tool loop, which
    offers no tools, takes the section `tools` out again (`tools.answer_with_tools`).
    """
    named = dict(system.parts)
    if notes:
        named[TOOLS_SECTION] = "\n".join(["", TOOLS_HEADING, *notes])
    if rules:
        named["other_chats"] = "\n".join(["", OTHER_CHATS_HEADING, *rules])
    if summaries:
        named["summaries"] = "\n" + summaries
    ordered = [(name, named[name]) for name in SECTIONS if name in named]
    # A part with a name that `SECTIONS` does not have yet is not dropped: it goes to the end.
    ordered += [(name, text) for name, text in named.items() if name not in SECTIONS]
    return join_system_prompt(ordered, system.stable_names)


def _system_prompt(settings: Any, parts: ReplyParts | OwnParts, **own: Any) -> SystemPrompt:
    """The system prompt of a reply or of her own message: the arguments that both take from the
    settings and the parts, and the arguments of the caller (`own`)."""
    return build_system_prompt(
        bot_name=parts.bot_name,
        chat_title=parts.chat_title,
        private=is_private_chat(parts.chat_id),
        memories=list(parts.memories),
        tone=parts.tone,
        tz=settings.tz_offset,
        muted_names=settings.muted_names,
        self_look=settings.self_look,
        taboos=parts.taboos,
        **own,
    )


def _build_once(state: ReplyState, parts: ReplyParts, *, settings: Any) -> Built:
    """The messages of one reply, with no budget.

    The order of the messages: one system message (its sections are in `SECTIONS`), the history,
    then the user turn with the `around` texts in front of it. The history and the user turn go
    through `normalize_chat_messages`. With tracing of the topic `prompt`, it writes the debug line
    `reply prompt` with the size of each section.
    """
    chat_id = parts.chat_id
    private = is_private_chat(chat_id)
    system = _system_prompt(
        settings,
        parts,
        roster=list(parts.roster),
        react_list=" ".join(settings.reaction_emoji),
        self_title=parts.self_title,
        self_state=state.text(),
        celebrations=list(parts.celebrations),
        locale=current_locale(),
        mood_tint=parts.mood_tint,
    )
    trimmed = list(parts.rows)
    history = format_transcript(
        trimmed,
        parts.bot_name,
        self_names=settings.self_names,
        index_tail=HISTORY_INDEX_TAIL,
        private=private,
    )
    # Map #ID to message row for reference resolution, prioritizing real message_id.
    # Legacy positional indices resolve via by_index, filtering turns older than 30 mins.
    by_mid, by_index = tail_ref_maps(trimmed, HISTORY_INDEX_TAIL)

    user_line = parts.user_line
    if not user_line:
        user_line = build_user_message(
            speaker=parts.speaker,
            text=parts.incoming or i18n_t("prompt_sent_photo"),
            chat_title=parts.chat_title,
            is_direct=parts.direct,
            reply=parts.quote,
            has_photo=bool(parts.photo_note),
        )
        if parts.photo_note:
            user_line += "\n" + i18n_t("prompt_image_note", note=parts.photo_note)

    tools = list(parts.tools)
    # One system message: the tool notes, the rules about her other chats and the summaries are
    # sections of it. Untrusted text from her other chats goes into the user turn, never into it.
    system = _system_message(
        system,
        notes=tool_notes(tools) if tools else [],
        rules=list(parts.rules),
        summaries=render_summaries(list(parts.summaries), settings.summary_chars),
    )
    around = list(parts.around)
    sizes = (
        *((name, len(text)) for name, text in system.parts),
        ("history", sum(len(m["content"]) for m in history if isinstance(m.get("content"), str))),
        ("around", sum(map(len, around))),
        ("user", len(user_line)),
    )
    messages = normalize_chat_messages([
        {"role": "system", "content": system},
        *history,
        {"role": "user", "content": "\n\n".join([*around, user_line])},
    ])
    if tracing("prompt"):
        turns = [f"{m.get('role')}:{len(m['content']) if isinstance(m.get('content'), str) else 'parts'}" for m in messages]
        trace(
            "prompt", "reply prompt", chat=chat_id, direct=parts.direct, messages=len(messages),
            chars=sum(len(m["content"]) for m in messages if isinstance(m.get("content"), str)),
            stable=system.stable_chars, tools=len(tools),
            spec_chars=len(json.dumps(tools, ensure_ascii=False)) if tools else 0, sections=[f"{name}:{size}" for name, size in sizes],
            newest=turns[-12:],
        )
    names = {parts.speaker, *(str(row.get(key) or "") for row in trimmed for key in ("name", "reply_to_name"))}
    return Built(tuple(messages), tuple(tools), by_mid, by_index, sizes, tuple(sorted(names - {""})))


def _trace_texts(what: str, chat_id: int, built: Built) -> None:
    """The text of the final prompt of `build` or `build_own` for the debug log, when the topic `prompt`
    is on. One time for each prompt: after the drops of the budget.

    The sections that do not change between replies (`SystemPrompt.stable_names`, the tools and the rules of a
    mode) give one line with a hash and the length of each (`trace.digest`). Each other section, and each part
    of `tail` (the user turn), gives one line with its text, cut to PROMPT_CHARS. That text can be chat text
    (memories, summaries, the roster, the user turn), so it goes through `trace.text`.
    """
    if not tracing("prompt") or not built.messages:
        return
    system = built.messages[0]["content"]
    if not isinstance(system, SystemPrompt):
        trace("prompt", f"{what} text unavailable", chat=chat_id, reason="no named sections")
        return
    last = built.messages[-1]
    content = last.get("content") if last.get("role") == "user" else None
    if isinstance(content, list):
        # A user turn with an image: its text parts, so the turn is not silent in the log.
        content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    tail: Sequence[tuple[str, str]] = (("user", content),) if isinstance(content, str) else ()
    hashed = system.stable_names | {TOOLS_SECTION, MODE_RULES_SECTION}
    trace("prompt", f"{what} stable", chat=chat_id,
          sections={name: f"{digest(text)}:{len(text)}" for name, text in system.parts if name in hashed})
    for name, text in (*((n, t) for n, t in system.parts if n not in hashed), *tail):
        if text:
            trace("prompt", f"{what} section", chat=chat_id, section=name, chars=len(text),
                  text=trace_text(text, limit=PROMPT_CHARS))


def _fit_history(parts: ReplyParts, settings: Any) -> ReplyParts:
    """Keep the longest suffix that fits with time gaps, then add link notes, newest first. A note goes whole
    or not at all, but the text of a long post in it is cut to the room (`link_digest.digest_note_in`)."""
    rows = [{**row, "link_note": ""} if row.get("link_note") else row for row in parts.rows]

    def space(start: int) -> int:
        bare = format_transcript(rows[start:], parts.bot_name, self_names=settings.self_names,
                                 index_tail=HISTORY_INDEX_TAIL, private=is_private_chat(parts.chat_id))
        return settings.history_chars - _chars(bare)

    start = 0
    room = space(start)
    if room < 0:
        # Removing the oldest row cannot add a gap, lengthen an anchor or change the reference time.
        end = len(rows)
        while start + 1 < end:
            mid = (start + end) // 2
            if space(mid) < 0:
                start = mid
            else:
                end = mid
        start = end
        room = space(start)
    omitted = 0
    for i in range(len(rows) - 1, start - 1, -1):
        row = parts.rows[i]
        if not row.get("link_note"):
            continue
        note = row["link_note"] if len(row["link_note"]) <= room else digest_note_in(row.get("link_digest") or "", room)
        if row.get("name") in (parts.bot_name, *settings.self_names):
            rows[i] = row
        elif note:
            rows[i] = {**row, "link_note": note}
            room -= len(note)
        else:
            omitted += 1
    log.info("History trimmed chat=%s rows_omitted=%s notes_omitted=%s limit=%s",
             parts.chat_id, start, omitted, settings.history_chars)
    return dataclasses.replace(parts, rows=tuple(rows[start:]))


def build(state: ReplyState, parts: ReplyParts, *, settings: Any) -> Built:
    """The messages of one reply (`_build_once`), in the budget of its mode (`MODE_BUDGETS`).

    A reply over its budget loses one part at a time in the order of `_drop_one`, and the messages are
    made again; one WARN line gives the sizes and what went. A reply that is still over the budget when
    nothing more can go is sent as it is.
    """
    mode = "reply_private" if is_private_chat(parts.chat_id) else "reply_group"
    budget = MODE_BUDGETS[mode]
    built = _build_once(state, parts, settings=settings)
    if 0 < settings.history_chars < dict(built.sizes)["history"]:
        parts = _fit_history(parts, settings)
        built = _build_once(state, parts, settings=settings)
    before = _chars(built.messages)
    dropped: list[str] = []
    while _chars(built.messages) > budget:
        step = _drop_one(parts)
        if step is None:
            break
        parts, name = step
        dropped.append(name)
        built = _build_once(state, parts, settings=settings)
    _note_drops(mode, parts.chat_id, dropped, before, _chars(built.messages), budget)
    _trace_texts("reply prompt", parts.chat_id, built)
    return built


@dataclass(frozen=True)
class OwnParts:
    """The blocks of a message that she starts herself (`build_own`), other than her state.

    `memories` is the texts for the memory section: the caller reads them (the newest summary, then
    the memories that a reply in this chat can use). `task` is the user turn: the lines of the chat
    and the instruction of the mode. The fixed rules of the mode are not here: `MODE_RULES` has them.
    `chat_title` is the name of the other person in a private chat, and empty in a group.
    `tool_note` is the note of the tool that the call offers; a call with no tool leaves the section `tools` out.
    """

    chat_id: int
    bot_name: str
    task: str
    tool_note: str = ""
    chat_title: str = ""
    tone: str = ""
    taboos: Any = None
    memories: tuple[str, ...] = ()
    now: datetime | None = None
    locale: str | None = None


def _build_own_once(mode: str, state_now: str, parts: OwnParts, *, settings: Any) -> Built:
    """The 2 messages of a message that she starts herself, with no budget: one system message and the task.

    `mode` is one of `OWN_MODES`. `state_now` is `HerState.now`. The system message has the sections
    of the system prompt with no roster, then `mode_rules` (`MODE_RULES[mode]`), with one empty
    line in front of each rule, and then `tools` (`OwnParts.tool_note`). With tracing of the topic
    `prompt`, it writes the debug line `own prompt` with the size of each section.
    """
    rules = MODE_RULES[mode]  # a mode that is not in `OWN_MODES` is a defect of the caller: KeyError
    system = _system_prompt(settings, parts, roster=[], now=parts.now, self_state=state_now, locale=parts.locale)
    named = list(system.parts)
    if rules:
        named.append((MODE_RULES_SECTION, "\n" + "\n\n".join(rules)))
    if parts.tool_note:
        named.append((TOOLS_SECTION, "\n" + parts.tool_note))
    system = join_system_prompt(named, system.stable_names)
    sizes = (*((name, len(text)) for name, text in system.parts), ("user", len(parts.task)))
    if tracing("prompt"):
        trace(
            "prompt", "own prompt", chat=parts.chat_id, mode=mode,
            chars=len(system) + len(parts.task), sections=[f"{name}:{size}" for name, size in sizes],
        )
    messages = ({"role": "system", "content": system}, {"role": "user", "content": parts.task})
    return Built(messages, (), {}, {}, sizes)


def build_own(mode: str, state_now: str, parts: OwnParts, *, settings: Any) -> Built:
    """The 2 messages of a message that she starts herself (`_build_own_once`), in the budget of the mode
    (`MODE_BUDGETS`). Over the budget, the memory texts go from the last one (the lowest score);
    who she is, her state, the rules of the mode and the task stay. One WARN line gives the sizes."""
    budget = MODE_BUDGETS[mode]
    built = _build_own_once(mode, state_now, parts, settings=settings)
    before = _chars(built.messages)
    dropped: list[str] = []
    while _chars(built.messages) > budget and parts.memories:
        parts = dataclasses.replace(parts, memories=parts.memories[:-1])
        dropped.append("memories")
        built = _build_own_once(mode, state_now, parts, settings=settings)
    _note_drops(mode, parts.chat_id, dropped, before, _chars(built.messages), budget)
    _trace_texts("own prompt", parts.chat_id, built)
    return built


