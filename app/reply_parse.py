"""The parser of her reply text: what the model wrote, made into the bubbles that she sends.

`parse_reply` and `parse_reply_bubbles` cut a raw answer into bubbles and read its directives (a sticker
emotion, a quote, a reaction, `[[felt]]`, `[[quiet]]`, `[[pass]]`, `[[wake]]`, `[[thought]]`).
`stream_reader` gives the part of a streamed answer that the stream shows. The words of the emotions
of a sticker (`emotion_words`) are here too. The reply, the input checks, her feelings and her messages
read the same parser, so it imports only the locale catalog and the shared types of the model client, and is below each of them.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from .i18n import template_variants
from .llm_types import without_thoughts
from .names import one_quote

_EMOTION_EMOJI: dict[str, list[str]] = {
    "happy": ["😂", "😄", "😁", "😊", "🤣", "😆", "🥳", "😹"],
    "speechless": ["😑", "😒", "🙄", "😐", "🤦", "😮‍💨", "🙃"],
    "angry": ["😡", "🤬", "💢", "😠", "👿"],
    "mocking": ["🤣", "😏", "😹", "😂", "😈"],
    "proud": ["😎", "😏", "😌", "🫡"],
    "wronged": ["🥺", "😢", "😭", "😞", "🥹"],
    "shocked": ["😱", "😲", "🤯", "😨", "😵"],
    "slacking": ["🥱", "😪", "🙃", "😶", "🛌"],
    "confused": ["🤔", "🤨", "❓", "😕", "🧐"],
}

_NEGATIVE_EMOTION = ["speechless", "angry", "mocking", "confused", "slacking"]

# Canonical mood ids are English. Older model output, prompts and other locales
# may still name a mood in their own words; these aliases keep them parseable.
EMOTION_IDS: tuple[str, ...] = tuple(_EMOTION_EMOJI)
_EMOTION_ALIASES: dict[str, str] = {
    # zh-CN (legacy directive vocabulary)
    "开心": "happy", "无语": "speechless", "生气": "angry", "嘲笑": "mocking", "得意": "proud",
    "委屈": "wronged", "震惊": "shocked", "摆烂": "slacking", "疑惑": "confused",
    # zh-TW
    "開心": "happy", "無語": "speechless", "生氣": "angry", "震驚": "shocked", "擺爛": "slacking",
    # ja
    "嬉しい": "happy", "呆れ": "speechless", "怒り": "angry", "からかい": "mocking", "ドヤ": "proud",
    "悲しい": "wronged", "驚き": "shocked", "だるい": "slacking", "困惑": "confused",
}


def normalize_emotion(raw: str | None) -> str | None:
    """Map a mood word in any supported form onto its canonical English id."""
    word = (raw or "").strip()
    if not word:
        return None
    low = word.lower()
    if low in _EMOTION_EMOJI:
        return low
    if word in _EMOTION_ALIASES:
        return _EMOTION_ALIASES[word]
    for alias, mood in _EMOTION_ALIASES.items():
        if alias in word:
            return mood
    for mood in _EMOTION_EMOJI:
        if mood in low:
            return mood
    return None


_DIRECTIVE_RE = re.compile(r"\[\[\s*(?:表情|sticker)\s*[:：]\s*([^\]]*?)\s*\]\]", re.IGNORECASE)
# Syntax: [[回复:N]] references current turn line, [[回复:#ID]] references historical message ID.
_QUOTE_DIRECTIVE_RE = re.compile(
    r"\[\[\s*(?:回复|reply)\s*[:：]\s*(#?)\s*(\d{1,12})(?:\s*\|\s*[^\]]*)?\s*\]\]",
    re.IGNORECASE,
)
_ANY_DIRECTIVE_RE = re.compile(
    r"\[\[\s*(?:回复|表情|回应|反应|感受|sticker|react|reply|felt|thought|quiet|link)\s*[:：][^\]]*?\]\]", re.IGNORECASE
)


# How the latest message aimed at her landed: [[felt:warm|tease|rude|hurt]].
# Never shown to members; app/feelings.py turns it into an affinity change.
FELT_IDS: tuple[str, ...] = ("warm", "tease", "rude", "hurt")
_FELT_DIRECTIVE_RE = re.compile(r"\[\[\s*(?:感受|felt)\s*[:：]\s*([^\]]*?)\s*\]\]", re.IGNORECASE)
# She chose not to answer the member of the latest message for some minutes: [[quiet:MINUTES]].
# Never shown to members; app/feelings.py validates it and app/handlers/core.py withholds the replies.
QUIET_MINUTES_MIN = 10
QUIET_MINUTES_MAX = 240
_QUIET_DIRECTIVE_RE = re.compile(r"\[\[\s*quiet\s*[:：]\s*([^\]]*?)\s*\]\]", re.IGNORECASE)


# Planning that the model wrote as a normal reply, with no 分析： style tag.
_PLANNING_RE = re.compile(
    r"作为群友"
    r"|(?:可以|应该|需要|不妨)[^。！？\n]{0,12}(?:调侃|吐槽|接话|回应|回复|搭话)(?:一句|一下|几句)"
    r"|(?:用户|发言者)(?:在问|想要|问的是|的意思)"
    # A note on how to answer, after a word on how the member asked (Haiku wrote
    # "Ann 认真问的，就照实说。" as a bubble before its answer).
    r"|(?:认真|正经|随口|随便|开玩笑|好奇)(?:地)?(?:问|说)(?:的|了)[，,]\s*(?:那)?(?:就)?(?:照实|老实|如实|正经|认真|简单|直接)(?:说|答|回答|回|讲)"
    # Her plan for the reply in her own words (from a bench of Haiku with a style prompt):
    # "我的回复应该是给 Mio 的简短口语。", "想到的回应：告诉 Mio ……".
    r"|我的(?:回复|回应|回答)(?:应该|要|得|需要)"
    # A numbered plan ("计划：1. 问她睡了没 2. ..."): Jev caught it in a private follow-up while private chats
    # still went to Jev.
    r"|^\s*(?:计划|計劃|plan)\s*[:：]\s*1[.、)]"
    r"|^\s*(?:想到的|打算的|准备的)(?:回应|回复|回答)(?:思路|方向)?[:：]"
    r"|\b(?:the user (?:is|wants|asked)|I should (?:reply|respond|answer))\b"
    r"|\b(?:stay in character|keep (?:the|my|her) persona)\b",
    re.IGNORECASE,
)
# A note to herself about her persona (2026-11-11 bench: "同时注意身份和性格，语气要自然一点"). It is
# only a note at the start of a chunk, as a full clause: a verb of keeping, then two persona words or 人设,
# then the end of the clause. "你"/"您" in it make it a line to a member ("注意你的语气和口吻"), and a word
# after the persona words makes it a normal sentence ("注意角色和风格搭配").
_PERSONA_WORD = r"(?:身份|性格|人设|语气|口吻|角色|风格)"
_CLAUSE_END = r"(?:[，,。！!；;～~…]+|$)"
_PERSONA_NOTE_RE = re.compile(
    r"\s*(?:同时|另外|还有|还要|并且|而且|也要|也|要|需要|得)?"
    r"(?:(?:注意|保持|记得|符合|贴合|维持|别忘了?|不要忘了?)[^你您。！？!?，,；;\n]{0,6}" + _PERSONA_WORD
    + r"[^你您。！？!?，,；;\n]{0,3}(?:和|与|、|及|跟)" + _PERSONA_WORD + r"(?:一致|统一|不变|的?设定)?"
    r"|(?:保持|符合|贴合|维持|别崩|不要崩|不崩)(?:好|住)?人设)\s*" + _CLAUSE_END
)
# A clause after the note that is more of the same note: about her persona words with no "你", or a
# limit on the length or the tone ("不要太长").
_STYLE_CLAUSE_RE = re.compile(
    r"\s*(?:[^你您，,。！!？?；;\n]*" + _PERSONA_WORD + r"[^你您，,。！!？?；;\n]*"
    r"|(?:不要|别|不能|不用)太[^你您，,。！!？?；;\n]{0,4})" + _CLAUSE_END
)
# She looked at a quiet chat and chose not to speak: [[pass]]. Nothing is sent.
_PASS_DIRECTIVE_RE = re.compile(r"\[\[\s*(?:pass|跳过)\s*\]\]", re.IGNORECASE)
# When she wants to look at a quiet chat again: [[wake 3h]].
_WAKE_DIRECTIVE_RE = re.compile(r"\[\[\s*wake\b([^\]]*)\]\]", re.IGNORECASE)
_WAKE_VALUE_RE = re.compile(r"(\d{1,4}(?:\.\d+)?)\s*(m|min|分)?", re.IGNORECASE)
# She brought up one of her thoughts: [[thought:ID]]. Never shown to members.
_THOUGHT_DIRECTIVE_RE = re.compile(r"\[\[\s*thought\s*[:：]\s*#?(\d{1,12})\s*\]\]", re.IGNORECASE)
# The page of one of her activities goes under this bubble: [[link:ID]]. Never shown to members:
# `her_state.attach_link` puts the address of the page in its place.
LINK_DIRECTIVE_RE = re.compile(r"\[\[\s*link\s*[:：]\s*([^\]]*?)\s*\]\]", re.IGNORECASE)
# React to message with emoji without body text. Emojis validated by Telegram platform.
_REACT_DIRECTIVE_RE = re.compile(
    r"\[\[\s*(?:回应|反应|react)\s*[:：]\s*([^\]\s|]{1,12}?)\s*(?:\|\s*(大|big))?\s*\]\]",
    re.IGNORECASE,
)
# The words of a directive, and the values that it can have.
_DIRECTIVE_VALUES = {
    "sticker|表情": "|".join([*EMOTION_IDS, *_EMOTION_ALIASES]),
    # One emoji, with its joined parts and its skin color. The first ones are older than the emoji blocks, and ★ is no emoji.
    "react|回应|反应": r"[☀☁☃☔☕☘☝☠☹☺♥⚠⚡⚽⛄⛅✅✈-✍✔✨❄❌❓❗❣❤⭐\U0001f170-\U0001faff][\ufe0f\u200d♀♂❤\U0001f170-\U0001faff]{0,9}(?:\|(?:大|big))?",
    "reply|quote|回复": r"#?\d{1,12}",
    "felt|感受": "|".join(FELT_IDS),
    "quiet": r"\d{1,3}",
    "thought": r"#?\d{1,12}",
    "link": r"a\d{1,9}",
}


def _one_directive(to_value: str, words: Iterable[str] = tuple(_DIRECTIVE_VALUES)) -> str:
    return "[ ]?(?:" + "|".join(f"(?:{word})(?:{to_value})(?:{_DIRECTIVE_VALUES[word]})" for word in words) + ")[ ]?"


# A directive that the model wrote in another form: `[[link a5]]`, `[react:👍]`, `[[quote:5]`. With one bracket on each side it
# needs the colon: `[felt hurt]` is a text. The word is in small letters, because `[[Reply 1988]]` is a title. Between backticks
# and after one it is code, but a face such as (`^´) has backticks too: a text with other signs than ASCII is no code. With one bracket after a letter or a digit it is code too, `row[link:a5]`, but an emoji is no code.
_LOOSE_DIRECTIVE_RE = re.compile(
    r"(?P<code>```[\s\S]*?```|`[ -_a-~]+`)|"
    rf"(?<![\[`])(?:\[\[{_one_directive('[ ]?[:：][ ]?|[ ]')}|(?<![A-Za-z0-9_])\[{_one_directive('[ ]?[:：][ ]?')}"
    rf"|\[{_one_directive('[ ]?[:：][ ]?', ['react|回应|反应'])})\]{{1,2}}(?!\]|\(\w*:?//)"
)


def mend_directives(raw: str) -> str:
    """The answer of the model with each directive in the form that the parse and the readers know. In another form, nothing was
    done and members saw it as text. A text in brackets with no valid value is no directive and stays."""

    raw, done, open_brackets = raw or "", 0, 0

    def right_form(found: re.Match) -> str:
        nonlocal done, open_brackets
        # The brackets of the text that are open here, with no code and no directive in the count.
        open_brackets = max(0, open_brackets + raw.count("[", done, found.start()) - raw.count("]", done, found.start()))
        done = found.end()
        if found["code"]:
            return found[0]
        # `[look [react:👍]]`: the second bracket at the end closes the one before the directive.
        after = "]" if open_brackets and found[0].endswith("]]") and not found[0].startswith("[[") else ""
        open_brackets -= len(after)
        word, value = re.split(r"[ ]?[:：][ ]?|[ ]", found[0].strip("[] "), maxsplit=1)
        return f"[[{'reply' if word == 'quote' else word}:{value}]]{after}"

    return _LOOSE_DIRECTIVE_RE.sub(right_form, raw)


# The start of a note of the model to itself, after the bracket: [心理活动：…], 【思考：…】, [23:50 …].
_NOTE_WORDS = "心理活动|心理|内心独白|内心|思考|分析|推测|推断|回复思路|动作|叹气|笑|白眼|撇嘴"
_NOTE_LABEL = rf"\s*(?:\d{{1,2}}:\d{{2}}(?::\d{{2}})?|{_NOTE_WORDS}|注意)[:：\s]"
_REASONING_PREFIX_RE = re.compile(rf"^{_NOTE_LABEL}")
# Any bracket left after the kept asides are removed.
_BRACKETS = {"(": ")", "（": "）", "[": "]", "【": "】"}
_OPEN = re.escape("".join(_BRACKETS))
_CLOSE = re.escape("".join(_BRACKETS.values()))
_ANY_BRACKET_RE = re.compile(rf"[{_OPEN}{_CLOSE}]")
_EMPTY_BRACKETS_RE = re.compile(rf"[{_OPEN}]\s*[{_CLOSE}]")
# A face in brackets, as (｡>﹏<｡), (≧▽≦) or (T_T): she can use it (2026-11-11). It has
# no CJK word and no word of 4 or more Latin letters or digits, and at least one sign that is
# not a Latin letter, a digit or a space. So (歪头), (thinking) and (OwO) are not faces.
_FACE_RE = re.compile(
    r"[(（](?=[^()（）\n]{1,14}[)）])(?![^()（）]*[\u3040-\u309f\u4e00-\u9fff])(?![^()（）]*[A-Za-z0-9]{4})"
    r"(?=[^()（）]*[^A-Za-z0-9\s()（）])[^()（）\n]{1,14}[)）]"
)
_UNCLOSED_THINKING_RE = re.compile(rf"^\s*[\[【]{_NOTE_LABEL}")
_UNCLOSED_TRAILING_THINKING_RE = re.compile(rf"(?:^|\n)\s*[\[【](?!\s*(?:笑|白眼|撇嘴)){_NOTE_LABEL}[^\]】]*$")

# In the place of the bracket of `:(` while a bubble is cleaned: it starts no aside and ends none.
_SAD_BRACKET = "\ue003"
_BRACKET_ACTION_RE = re.compile(
    rf"(?:(?<!\])\((?!https?://)[^（()）{_SAD_BRACKET}]{{0,50}}\)|（[^（()）{_SAD_BRACKET}]{{0,50}}）)|"
    rf"[【\[]{_NOTE_LABEL}[^】\]]*?[】\]](?!\()"
)

# Where a note can start. In （） a label has a colon, and a time or 注意： is no label: it can be a plan or advice of hers.
# Half-width round brackets are not here, because `:(` and `:)` have them too.
_NOTE_RE = re.compile(rf"(?<!\[)[\[【](?={_NOTE_LABEL})|（(?=[^\S\n]*(?:{_NOTE_WORDS})[:：])")
_NOTE_CLOSERS = {k: v for k, v in _BRACKETS.items() if k != "("}
_LINK_TARGET_RE = re.compile(r"\(https?://", re.IGNORECASE)
# In the place of a note until the split: the separators next to it keep their meaning.
_NOTE_SLOT = "\ue002"
_LINK_NOTE_SLOT = "\ue004"


def _bracket_ends(text: str) -> dict[int, int]:
    """The end of each closed pair of `_NOTE_CLOSERS`, by the position where the pair starts."""
    ends: dict[int, int] = {}
    waiting: dict[str, list[int]] = {closer: [] for closer in _NOTE_CLOSERS.values()}
    for found in _ANY_BRACKET_RE.finditer(text):
        mark = found.group()
        if mark in _NOTE_CLOSERS:
            waiting[_NOTE_CLOSERS[mark]].append(found.start())
        elif waiting.get(mark):
            ends[waiting[mark].pop()] = found.end()
    return ends


_LIST_END = re.compile(r"^[^\S\n]*(?:\d+|[a-zA-Z])[)）]", re.MULTILINE)
_ACTION_KEEP = re.compile(r"[\d={};`\[\]【】]|https?://|^\s*注意[:：]", re.IGNORECASE)


def _round_actions(text: str) -> dict[int, int | None]:
    """Short actions across breaks. An open pair holds only the preview, never the final text."""
    if not ("\n" in text or "||" in text) or not ("（" in text or "(" in text):
        return {}

    def mask(m: re.Match) -> str:
        return " " * len(m[0])

    # Keep offsets. Neither the end of a face nor the number of a list closes an action.
    scan = _FACE_RE.sub(mask, text)
    scan = _HALF_BRACKET_RE.sub(lambda m: mask(m) if m[1] else m[0], scan)
    scan = _LIST_END.sub(mask, scan)
    waiting: list[int] = []
    pairs: dict[int, int | None] = {}
    for found in re.finditer(r"[()（）]", scan):
        if found[0] in "(（":
            waiting.append(found.start())
        elif waiting and _BRACKETS[scan[waiting[-1]]] == found[0]:
            pairs[waiting.pop()] = found.end()
        else:
            waiting.clear()
    pairs.update(dict.fromkeys(waiting))
    actions: dict[int, int | None] = {}
    for start, end in pairs.items():
        stop = end - 1 if end else len(text)
        if stop - start > 51 or _NOTE_RE.search(text, start, stop):
            continue
        body = text[start + 1:stop]
        if _ACTION_KEEP.search(body) or _LIST_END.search(body) or re.match(_SOFT_LAUGH, body):
            continue
        # Keep both edges: a break can need the next character to count as a separator.
        flat, count = _SEGMENT_SPLIT_RE.subn(" ", text[start:stop + 1])
        if not 1 <= count <= 2 or flat[1].isspace() or (end and flat[-2].isspace()):
            continue
        # A word before the pair lets the one-line parser recognize a date, a unit or a function.
        if end and _clean_segment("word" + flat) != "word":
            continue
        actions[start] = end
    return actions


def _note_spans(text: str, *, actions: bool = True) -> list[tuple[int, int, bool]]:
    """(start, end, closed) of each note of the model to itself in brackets, with its line breaks and bubble marks.

    They are part of the note: a split there sent the later lines of the note as bubbles. An open note goes
    to the end of the text, and a closed note in it has its own span. The text of a link is no note.
    """
    starts = [found.start() for found in _NOTE_RE.finditer(text)]
    ends: dict[int, int | None] = dict(_bracket_ends(text)) if starts else {}
    if actions and (extra := _round_actions(text)):
        starts = sorted([*starts, *extra])
        ends.update(extra)
    spans: list[tuple[int, int, bool]] = []
    after = 0
    for start in starts:
        end = ends.get(start)
        if start < after or (end and text[start] == "[" and _LINK_TARGET_RE.match(text, end)):
            continue
        spans.append((start, end or len(text), end is not None))
        after = end or after
    return spans


def _strip_notes(text: str, slot: str = "", *, open_too: bool = False, link_id: str = "") -> str:
    """The text with `slot` in the place of each closed note. With `open_too`, an open square note at the start of a
    line takes the rest of the text."""
    kept: list[str] = []
    last = 0
    for start, end, closed in _note_spans(text):
        if closed:
            kept += text[last:start], slot
            if link_id and any(m[1].strip().lower() == link_id for m in LINK_DIRECTIVE_RE.finditer(text, start, end)):
                # A reconstructed tag can close an earlier incomplete directive across several bubbles.
                kept[-1] = _LINK_NOTE_SLOT
            last = end
        elif open_too and text[start] in "[【" and text[start - 1 : start] in ("", "\n"):
            return "".join((*kept, text[last:start], slot))
    return "".join(kept) + text[last:]


def _is_standalone_bracket_block(chunk: str) -> bool:
    """True if chunk is entirely wrapped in brackets as a thinking, action, or reasoning block."""
    stripped = chunk.strip()
    if len(stripped) < 2:
        return False
    if stripped.startswith("[[") and stripped.endswith("]]"):
        return False
    # Withhold unclosed truncated thinking block in final replies
    if _UNCLOSED_THINKING_RE.match(stripped):
        close_b = "]" if stripped.startswith("[") else "】"
        if close_b not in stripped:
            return True
    if _FACE_RE.fullmatch(stripped):
        return False
    full = _full_width_asides(stripped)
    if _ASIDE_RE.fullmatch(full):
        # An allowed short aside, such as （气鼓鼓） or (笑), can be a bubble of its own.
        return False
    if (stripped.startswith("(") and stripped.endswith(")")) or (
        stripped.startswith("（") and stripped.endswith("）")
    ):
        # Asides around plain words, as in （笑）好（逃） or （笑）一共 120（每人 40）, do not make the bubble a block.
        # Any other bracket, such as a monologue or an unclosed note, keeps it a block, and so does a note between them.
        rest = _put_for_details(_ASIDE_RE.sub("", full), lambda _: "")
        had_aside = rest != full
        return not had_aside or bool(_ANY_BRACKET_RE.search(rest)) or _NOTE_SLOT in rest
    if (stripped.startswith("[") and stripped.endswith("]")) or (
        stripped.startswith("【") and stripped.endswith("】")
    ):
        if stripped.startswith("[") and "](" in stripped:
            return False
        inner = stripped[1:-1].strip()
        return bool(_REASONING_PREFIX_RE.match(inner))
    return False
# Splitting rule: 3+ consecutive pipes, blank lines, or a line break before more text trigger segments. The spaces after a
# line break (an indent, or the space that the parse writes for a directive) belong to the break: without them the two
# lines became one bubble with a comma after the full stop.
# Streaming and final output share identical split patterns ensuring prefix alignment.
# Also 2 pipes between two characters that are not ASCII: the model sometimes writes `||` for
# `|||`, and the bubble went out with the mark in it (the talk bench, 2026-11-11). `a || b` in
# a line about code has ASCII next to the pipes, so it stays.
_SEGMENT_SPLIT_RE = re.compile(r"\|{3,}|(?<=[^\x00-\x7f]) ?\|\| ?(?=[^\x00-\x7f])|\n{2,}|\n[^\S\n]*(?=\S)")

# A directive as the parse reads it, or one that is still open at the end of the answer so far. A separator inside
# it does not end a bubble: the parse removes the directive as a whole.
_STREAM_DIRECTIVE_RE = re.compile(r"\[\[[^\]]*(?:\]\]|\]?\Z)")


def _separators(text: str) -> Iterator[tuple[int, int]]:
    """Between table rows, the outer bars of `|||||` belong to the rows."""
    start = 0
    for match in _SEGMENT_SPLIT_RE.finditer(text):
        left, right = match.span()
        if right - left >= 5 and text[left] == "|" and _is_markdown_table_row(text[start:left + 1]):
            left += 1
            right -= 1
        yield left, right
        start = right


def _stream_cut(raw: str) -> int:
    """The end of the complete bubbles in the answer so far: the start of the last separator (`_SEGMENT_SPLIT_RE`)
    that is not inside a directive or a note of the model to itself, or 0."""
    inside = [found.span() for found in _STREAM_DIRECTIVE_RE.finditer(raw)]
    inside += [(start, end) for start, end, _ in _note_spans(raw)]
    for left, _ in reversed(list(_separators(raw))):
        if not any(start <= left < stop for start, stop in inside):
            return left
    return 0


def stream_bubble_reader(
    *, bot_name: str = "", max_segments: int = 5, max_sentences: int = 0, hour: int = -1, names: Iterable[str] = (),
) -> Callable[[str], _Bubble | None]:
    """Read the first complete bubble, with its quote and prefix, or None until it is complete.
    When later bubbles go over `max_segments`, the limit can join the next bubble to the first one. The text
    on screen is then the start of the sent bubble, and the last edit adds the rest.

    A bubble is complete when a separator follows it (`_stream_cut`). The guard and the parse of the full
    answer (`drop_reasoning_lines`, then `parse_reply_bubbles` with the same options) read the complete bubbles
    here, so a later word cannot make a shown bubble a plan line, nor change its greeting, its name prefix or
    its cut (a bubble on screen cannot be taken back without a visible edit). The last bubble of the
    answer is never complete here: an answer of one bubble is sent when it is complete, with no stream. With
    `max_segments` 1 nothing is shown: the limit can leave out the first bubble and send the second (`_fit_bubbles`).

    The guard and the parse run in the event loop, so they run only when one more bubble is complete, not for
    each chunk.
    """
    names = tuple(names)
    done = ""
    shown = None

    def read(raw: str) -> _Bubble | None:
        nonlocal done, shown
        raw = raw or ""
        complete = raw[:_stream_cut(raw)] if max_segments > 1 else ""
        if complete != done:
            bubbles, _ = parse_reply_bubbles(
                drop_reasoning_lines(mend_directives(complete), bot_name), max_segments=max_segments, sticker_enabled=False,
                max_sentences=max_sentences, hour=hour, names=names,
            )
            done, shown = complete, bubbles[0] if bubbles else None
        return shown

    return read


def stream_reader(**options: Any) -> Callable[[str], str]:
    """The visible text for callers that do not send the bubble."""
    read = stream_bubble_reader(**options)
    return lambda raw: bubble.text if (bubble := read(raw)) else ""


def stream_text(raw: str, **options: Any) -> str:
    """The text that `stream_reader(**options)` gives for one answer so far."""
    return stream_reader(**options)(raw)


# Strip accidental message index prefixes like #12345) or 12345) without affecting plain numbers.
_LINE_TAG_RE = re.compile(
    r"^\s*(?:#\s*\d{1,12}\s*[)）]?|#?\d{1,12}\s*[)）])\s*",
    re.MULTILINE,
)
# Strip duplicated quotation transcript prefixes prepended before actual text.
_REPLY_PREFIX_RE = re.compile(
    r"^\s*[（(]\s*(?:回复|reply(?:\s+to)?\s)\s*[^：:\n]{1,32}\s*[:：][^）)\n]*[）)]\s*",
    re.MULTILINE | re.IGNORECASE,
)
_BARE_REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:回复\s*|reply(?:\s+to)?\s+)[@#]?\S{1,32}\s*[:：]\s*",
    re.MULTILINE | re.IGNORECASE,
)
# A face that starts with a colon: `:(`, `:-)`, `:3`, `:D`. It is part of her words: its bracket was taken for an aside, and its
# colon for the end of a label, and the words next to it did not go out.
_BRACKET_FACE = rf"[:;=][-']?[){_SAD_BRACKET}]"
_COLON_FACE = rf"(?:{_BRACKET_FACE}|[:;=][-']?[DPp3](?!\w))"
_HALF_BRACKET_RE = re.compile(r"([:;=][-']?)?([()])")


def _mark_sad_faces(text: str) -> str:
    """The text with `_SAD_BRACKET` in each `:(` that no bracket closes. `动作:(摇头)` has a pair, so it is an aside, and so has
    `动作:(摇头:)`. With no word right after the bracket, `:( … :)` is two faces."""
    waiting: list[tuple[int, bool]] = []
    for found in _HALF_BRACKET_RE.finditer(text):
        at, face = found.start(2), bool(found[1])
        if found[2] == "(":
            waiting.append((at, face))
        elif waiting and not (face and waiting[-1][1] and not text[waiting[-1][0] + 1].isalnum()):
            waiting.pop()
    marks = list(text)
    for at, face in waiting:
        if face:
            marks[at] = _SAD_BRACKET
    return "".join(marks)


# A short label and a colon at the start, as the model writes for a role (`Nami：`). A digit before
# a colon and a digit (`10:30`, `明天10:30`) and a URL scheme (`http://`) are not a label: they keep
# their text.
_ROLE_PREFIX_RE = re.compile(
    r"^\s*(?![^:：\n]{0,8}\d\s*[:：]\s*\d)(?:[A-Za-z0-9_\u4e00-\u9fa5]{1,8}\s*)?"
    rf"(?!{_COLON_FACE})[:：]\s*(?!//)(?=\S)"
)
# What the model can copy in front of the name of a history line: the line number, the clock, bold marks.
_NAME_LEAD_RE = re.compile(r"^\s*(?:#?\d{1,12}\s*[)）]\s*)?(?:\[\d{1,2}:\d{2}\]\s*)?\**\s*")
# The longest name that `_name_prefix` looks for, in characters.
_NAME_PREFIX_CHARS = 64


def _name_prefix(text: str, names: Iterable[str]) -> str:
    """`text` without one of `names` and a colon at its start (`Yuki Mio：hello` gives `hello`).

    The model can copy the form of a history line, `#41) [10:30] Name：text`. `_ROLE_PREFIX_RE` finds
    only a short name with no space; this function finds each name that the caller gives (her names
    and the names in the prompt of the reply), with any characters and any case, also after a line
    number, a clock or bold marks, and with the marks of `names.quoted` (`"Yuki Mio" (you)：hello`).
    A name of digits only is not looked for (`10:30`). The
    text is the same when no name is at its start, or when nothing follows the colon.
    """
    start = text[_NAME_LEAD_RE.match(text).end():]
    for name in sorted({n.strip() for n in names if n and n.strip()}, key=len, reverse=True):
        if len(name) > _NAME_PREFIX_CHARS or name.isdigit():
            continue
        # A line that answers another one has `（回复 other：text）` between the name and the colon (`persona`).
        shown = re.escape(one_quote(" ".join(name.split())))
        label = rf'(?:{re.escape(name)}|{shown}|["“]{shown}["”])(?:\s*[（(]you[)）])?'
        found = re.match(label + rf"\**\s*(?:[（(]\s*回复 (?:[^（()）:：\n]|[（(][^（()）\n]*[)）]){{1,40}}[:：](?:[^（()）\n]|[（(][^（()）\n]*[)）])*[)）]\s*)?(?!{_BRACKET_FACE})[:：]\s*(?!//)(?=\S)", start, re.IGNORECASE)
        if found:
            return start[found.end():]
    return text
# Markdown marks. Telegram shows the text as it is, so `**bold**` or `~~x~~` would show the marks.
# `>` is a mark only as a quote at the start of a line: a `>` in the text, as in `><`, `>_<`,
# `a > b` or `->`, is her words (2026-11-11: `一上来就 >< 犯规` went out as `一上来就 < 犯规`).
# For the same reason one `_` is removed only around a word (`_word_`), not in `>_<` or `a_b`.
# A single star between a number or `)` and a number or `(` is multiplication, not Markdown,
# with a space on both sides or on none. The same for a letter alone (`a*b`, `2*x`) and for a power (`2**8`), but not when
# more stars follow the word: `I*m*` and `3**5**` are marks. `C#` and `F#` are names; any other `#` is a mark.
_MD_RE = re.compile(
    r"(?P<product>(?<=[0-9)])\*(?=[(0-9])|(?<=[0-9)] )\*(?= [(0-9])"
    r"|(?:(?<=[0-9)])|(?<![A-Za-z0-9*][A-Za-z])(?<=[A-Za-z]))\*(?=(?:[A-Za-z]|\d{1,9})(?![A-Za-z0-9*])|\()"
    r"|(?<=[0-9)])\*\*(?=\d{1,9}(?![0-9*])|\()(?![^\s*]*\*\*(?![0-9(]))"
    r"|(?<![A-Za-z0-9][A-Za-z])(?<=[A-Za-z])#(?![A-Za-z0-9#]))"
    r"|[*#]+|_{2,}"
)
# `code` loses its marks. One backtick alone stays: a face can have one, as (´･ω･`).
_MD_CODE_RE = re.compile(r"`+([^`\n]+)`+")
# `~~x~~` is struck text. One `~`, or `~~~` after a word, is her own mark and stays (2026-11-11).
_MD_STRIKE_RE = re.compile(r"~~(?=[^\s~])([^\n]*?[^\s~])~~(?!~)")
# `_word_`: the first `_` at the start or after a space or an opening bracket, the second before the
# end, a space or a punctuation mark, and a letter, digit or CJK character next to each `_` inside.
# So `^_^ 好呀 ^_^` and `-_- 行吧 ._.` keep their `_`.
_MD_ITALIC_RE = re.compile(
    r"(?:^|(?<=[\s(（\[【「“]))_([^\W_](?:[^_\n]*?[^\W_])?)_(?=$|[\s,.!?;:，。！？；：、…)）\]】」”~～])"
)
# A quote mark: `>` (or `>>`) at the start of a line, then a letter or CJK character, with or
# without a space. Not before `<`, `=`, a digit or an emoticon: `>30 度`, `>=3`, `> <`, `>w<` stay.
_QUOTE_MARK_RE = re.compile(r"^[ \t]*(?:>[ \t]*)+(?=[^\W\d_])(?![^\s<]{0,2}<)", re.MULTILINE)
# An emoticon with `_` at the start or the end of a bubble: `-_-`, `T_T`, `^_^`, `._.`, `>_<`.
_EMOTICON_EYE = r"[-^>=<.;:'TQUOouvx0@¬~]"
_LEAD_EMOTICON_RE = re.compile(rf"^(?:{_EMOTICON_EYE}_+{_EMOTICON_EYE}|{_COLON_FACE})")
_TRAIL_EMOTICON_RE = re.compile(rf"{_EMOTICON_EYE}_+{_EMOTICON_EYE}$")
# Filter stray HTML tags (tg-spoiler, b, i, code, br) to maintain clean dialogue presentation. The first letters are enough:
# `<strong>` and `<answer>` go too.
_HTML_TAG_RE = re.compile(
    r"</?(?:tg-spoiler|b|i|u|s|code|pre|a|p|div|span|br)[^>]*>", re.IGNORECASE
)


# A closing tag, a tag with nothing but its name, one with a value and one with a slash at its end.
_SURE_TAG_RE = re.compile(
    r"</.*|<(?:b|i|u|s|a|p|code|pre|br|div|span|strong|strike|small|sub|sup|ins|img|ul|tg-spoiler|blockquote)\s*>|<[^>]*(?:=\s*[\"']|/\s*>).*",
    re.IGNORECASE | re.DOTALL,
)


def _strip_tags(text: str) -> str:
    """`text` with no HTML tag. A `<` right after a Latin letter or a digit is a comparison or a type (`a<b and c>d`,
    `Vec<str>`) when it is not surely a tag and nothing closes it: the first went out as `ad`."""

    def one(found: re.Match) -> str:
        tag = found.group()
        if _SURE_TAG_RE.fullmatch(tag) or not re.match(r"[A-Za-z0-9]", text[max(0, found.start() - 1):found.start()]):
            return ""
        name = re.match(r"<([\w-]+)", tag)[1].lower()
        return "" if f"</{name}" in text[found.end():].lower() else tag

    return _HTML_TAG_RE.sub(one, text)


# Filter trailing incomplete directives at line end to prevent internal syntax leakage. A directive that closes on
# a later line is complete (a quote can have a line break or a `[`): `_take_bubble_tags`
# removes it. A `[[` before the end starts another directive, so the first one never closes.
_DANGLING_DIRECTIVE_RE = re.compile(
    r"\[\[\s*(?:回复|reply|回应|react|表情|sticker|贴纸|反应|感受|felt|thought|wake|quiet|link)(?!(?:[^\[\]]|\[(?!\[))*\]\])[^\]\n]{0,24}$",
    re.IGNORECASE | re.MULTILINE,
)
# Filter unclosed action brackets generated during streaming while preserving regular alphanumeric text.
# Cuts text that was truncated after an open bracket. A lone trailing （ stays: she can trail off.
# `（草` is her soft laugh, a form with no closing bracket (2026-11-20). It is not a cut
# text: it stays at the end of a bubble and before a mark or a space (`（草，后来呢`), also as `（草草`
# before words. A single 草 in `（草莓` starts a word.
_SOFT_LAUGH = r"(?:草{2,}|草(?:$|[^\w（()）]))"
_DANGLING_BRACKET_RE = re.compile(
    rf"(?:[\[【]|[（(](?!{_SOFT_LAUGH}))[^{_OPEN}{_CLOSE}\nA-Za-z0-9{_SAD_BRACKET}]{{1,24}}$"
)
# The half-width form `(草` is written as `（草`. Not after a letter or a digit (`f(草` is not a laugh).
_SOFT_LAUGH_RE = re.compile(rf"(?<![A-Za-z0-9_])\((?={_SOFT_LAUGH})")
# The assistant voice of the model ("作为一个AI，…", "希望对你有帮助"). It goes only when the phrase is the clause: with a
# lead such as 抱歉 before it, and particles or an emoji after it. The same words inside a sentence are her own: the
# filter took the whole clause for 建议你 or 我无法, and "建议你先别升级" went out as nothing.
_AI_CLAUSE_PUNCT = "，,。；;！？!?"
_AI_CLAUSE_REST = rf"[^{_AI_CLAUSE_PUNCT}\n]*"
_AI_CLAUSE_END = rf"(?:[的吗呢么哦啦呀啊]|[^\w{_AI_CLAUSE_PUNCT}\n])*(?=[{_AI_CLAUSE_PUNCT}\n]|\Z)"
_AI_TELL_RE = re.compile(
    rf"(?:\A|(?<=[{_AI_CLAUSE_PUNCT}\n]))(?:"
    r"(?:我|但是?|不过|因为|毕竟|抱歉|对不起|不好意思|请问|以上(?:内容)?|\s)*(?:"
    # "作为一个AI我不会饿" keeps "我不会饿", as "作为一个AI，我不会饿" does.
    r"作为(?:一个|一名|一款|[你您]的)?(?:\s*(?:AI|人工智能|(?:大型?)?语言模型|助手|机器人))+"
    rf"(?:\s*(?=我)|{_AI_CLAUSE_END}|\s*(?:无法|没有|没办法|不能|不会|只能){_AI_CLAUSE_REST})"
    # A plain "我是一个AI" stays: it is her answer to a member who asks if she is one.
    rf"|我是一个(?:\s*(?:AI|人工智能|智能))?\s*(?:(?:大型?)?语言模型|助手){_AI_CLAUSE_END}"
    rf"|(?:我没办法帮你|我理解你的感受|有什么可以帮到你|希望对你有帮助|请注意(?:一下)?){_AI_CLAUSE_END})"
    rf"|{_AI_CLAUSE_REST}?我无法(?:提供|协助|回答|满足|帮助|为[你您]|帮[你您](?:解决|完成|处理|回答)|访问互联网){_AI_CLAUSE_REST})"
    rf"[{_AI_CLAUSE_PUNCT}]?"
)


def emotion_words(emotion: str | None) -> list[str]:
    """The mood's canonical id plus its word in every loaded locale.

    Sticker tags are written by the tagging model in the chat's language, so
    keyword matching needs the localized words, not just the English id.
    """
    mood = normalize_emotion(emotion)
    if not mood:
        return [emotion.strip()] if emotion and emotion.strip() else []
    words = [mood]
    for word in template_variants(f"emotion_{mood}"):
        if word and word not in words:
            words.append(word)
    return words


def emotions_to_emoji(emotion: str) -> list[str]:
    """Map a mood (canonical id or any alias) onto candidate Telegram sticker emojis."""
    mood = normalize_emotion(emotion)
    return list(_EMOTION_EMOJI[mood]) if mood else []


def default_emotion() -> str:

    return random.choice(_NEGATIVE_EMOTION)


# Fallback emotion inference vocabulary matched by precedence, using multi-character phrases.
_EMOTION_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("wronged", ("呜呜", "哭", "委屈", "难过", "可怜", "ぴえん", "泣い")),
    (
        "angry",
        (
            "气死",
            "好烦",
            "烦死",
            "讨厌",
            "闭嘴",
            "别闹",
            "过分",
            "annoying",
            "shut up",
            "むかつく",
            "うるさい",
        ),
    ),
    (
        "shocked",
        (
            "卧槽",
            "我去",
            "啊这",
            "什么鬼",
            "吓死",
            "震惊",
            "wtf",
            "omg",
            "まじか",
            "えっ",
            "やばい",
        ),
    ),
    (
        "mocking",
        ("就这", "太菜", "菜鸡", "笑你", "蠢", "啧啧", "noob", "skill issue", "ざこ", "草生える"),
    ),
    ("proud", ("那当然", "必须的", "厉害吧", "哼哼", "略略", "我赢", "too easy", "ふふん", "ドヤ")),
    (
        "slacking",
        (
            "摆烂",
            "躺平",
            "累了",
            "好困",
            "困了",
            "想睡",
            "不想动",
            "so tired",
            "sleepy",
            "眠い",
            "疲れた",
            "だるい",
        ),
    ),
    (
        "speechless",
        (
            "无语",
            "算了",
            "行吧",
            "离谱",
            "服了",
            "呵呵",
            "懒得",
            "speechless",
            "whatever",
            "呆れ",
            "はぁ",
        ),
    ),
    (
        "confused",
        (
            "为啥",
            "为什么",
            "咋回事",
            "不懂",
            "啥意思",
            "迷惑",
            "confused",
            "なにそれ",
            "どういうこと",
        ),
    ),
    (
        "happy",
        (
            "哈哈",
            "笑死",
            "好耶",
            "开心",
            "好棒",
            "喜欢",
            "嘿嘿",
            "haha",
            "lmao",
            "rofl",
            "awesome",
            "やった",
            "嬉しい",
            "すごい",
        ),
    ),
)


def infer_emotion(text: str) -> str | None:
    """Guess a mood from the wording itself, for replies with no directive."""
    body = (text or "").strip().lower()
    if not body:
        return None
    best: str | None = None
    best_hits = 0
    for name, hints in _EMOTION_HINTS:
        hits = sum(1 for hint in hints if hint in body)
        if hits > best_hits:
            best, best_hits = name, hits
    return best


def pick_auto_emotion(segments: list[str], *, chance: float, roll: float) -> str | None:
    """推断或抽取兜底情绪；传入显式 roll 保持测试可重现。"""
    if chance <= 0.0 or not segments:
        return None
    if roll >= chance:
        return None
    return infer_emotion(" ".join(segments))


# Strip bracketed tags containing only emojis, numbers, or delimiters while keeping semantic labels.
_TAG_RE = re.compile(r"[ \t]?[\[［]([^\[\]［］]{0,12})[\]］]")


def _strip_emoji_tags(text: str) -> str:
    """Drop `[🤨]`-style tags, keeping labels that carry words or letters."""

    def repl(match: re.Match) -> str:
        inner = match.group(1).strip()
        if match.start() and _INDEX_RE.match(text, match.start()):
            return match.group()
        if inner and all(ch.isdigit() or not ch.isalnum() for ch in inner):
            return ""
        return match.group(0)

    return _TAG_RE.sub(repl, text)


# Sentence terminal punctuation set excluding internal clause pauses like commas and semicolons.
_SENTENCE_END = re.compile(r"[。！!？?…]+")


def normalize_cjk_punctuation(text: str) -> str:
    """将中文语境半角标点转为全角；保留数字小数、千分位、纯英文及 URL 链接标点。"""
    if not text:
        return text

    # Normalize half-width commas adjacent to CJK characters into full-width Chinese commas.
    text = re.sub(rf"(?<=[{_CJK}]),(?=\S)|(?<=\S),(?=[{_CJK}])", "，", text)
    # Normalize trailing or CJK-adjacent periods into full-width Chinese periods without corrupting decimals.
    text = re.sub(rf"(?<=[{_CJK}])\.(?!\d|\.)", "。", text)
    # Normalize half-width question marks and exclamation marks in CJK contexts.
    text = re.sub(rf"(?<=[{_CJK}])[?？]+", "？", text)
    text = re.sub(rf"(?<=[{_CJK}])[!！]+", "！", text)
    text = re.sub(rf"(?<=[{_CJK}]);", "；", text)
    text = re.sub(rf"(?<=[{_CJK}]):(?=[{_CJK}])", "：", text)
    return text


def _cap_sentences(text: str, limit: int) -> str:
    """按句末标点截断正文至多 limit 句（<=0 不限），确保流式与定稿截断口径一致。"""
    if limit <= 0:
        return text
    hits = list(_SENTENCE_END.finditer(text))
    if len(hits) < limit:
        return text
    end = hits[limit - 1].end()
    # An aside right after the last kept sentence, as in 好吗？（笑）, goes with it,
    # unless it opens the next sentence (好吗？（小声）其实…).
    aside = _ASIDE_RE.match(text, len(text) - len(text[end:].lstrip()))
    if aside and not text[aside.end() :].lstrip()[:1].isalnum():
        end = aside.end()
    return text[:end].strip()


_UNIT_NUMERAL = r"[一二三四五六七八九十百千万两几多\d]"
_ORPHAN_UNIT_RE = re.compile(
    rf"(?<!{_UNIT_NUMERAL})({_UNIT_NUMERAL}+(?:个|多)?)\s*[，,、]\s*"
    r"([GMBKTgmbkt][Bb]?|[Hh][Zz]|[Ff][Pp][Ss]|[WwVvAa]|帧|瓦|寸|度)(?=[，,、\s]|$)"
)


# The start of a Markdown table row: a pipe, a cell with a character that is not a space, and a second pipe.
# The spaces before that character are `[^\S\n]*`, not `[^|\n]*`: two runs that can match the same text take
# quadratic time on a line with no second pipe (48 s at 16,000 characters).
_TABLE_PREFIX_RE = re.compile(r"^\|[^\S\n]*[^|\s][^|\n]*\|")


def _is_markdown_table_row(text: str) -> bool:
    """判定文本是否为有效 Markdown 表格行，保护单列与多列表格结构。"""
    text = text.strip()
    return text.startswith("|") and text.endswith("|") and any(
        char != "|" and not char.isspace() for char in text
    )


def _tidy_finish(text: str) -> str:
    """The marks and the edges of a bubble, the same for the stream and the sent text."""
    # Preserve natural sentence-ending punctuation while collapsing duplicated periods and semicolons.
    text = re.sub(r"[。]{2,}", "。", text)
    text = re.sub(rf"(?!{_COLON_FACE})[；;]+", "；", text)
    # Absorb whitespace-separated consecutive commas and enumeration marks.
    text = re.sub(r"(?:[，,、]\s*){2,}", "，", text)
    text = re.sub(r"[，,、]+(?=[。！!？?…])", "", text)
    text = _ORPHAN_UNIT_RE.sub(r"\1\2", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = normalize_cjk_punctuation(text)
    # Retain literal to satisfy AST source guard invariants.
    text = _strip_edges(text, " ，,、:：-—·")
    text = strip_quote_edges(text)
    if _is_markdown_table_row(text):
        return text

    # Table prefix monotonicity guard: stably retain leading pipes when two or more column dividers exist.
    # Strip leading pipe only for non-table dangling pipes without subsequent table formatting.
    if text.startswith("|") and text.endswith("|"):
        text = strip_quote_edges(text.strip(" |").strip(" ，,、:：-—·"))
    elif text.startswith("|"):
        # A table row has a cell between its first two pipes (`| a | b`), or it is the separator row. Two pipes with
        # nothing between them (`||不`) are not a table: they are cut like one pipe.
        is_table_prefix = bool(_TABLE_PREFIX_RE.match(text) or re.match(r"^\|\s+[-:]{2,}", text))
        if not is_table_prefix:
            text = strip_quote_edges(text.lstrip(" |").lstrip(" ，,、:：-—·"))
    elif text.endswith("|"):
        text = strip_quote_edges(text.rstrip(" |").rstrip(" ，,、:：-—·"))
    return strip_quote_edges(_strip_edges(text, " ，,、:：-—·"))


# Quote and title marks: opener -> closer. A mark at an edge of a bubble goes only when it has no partner
# in the bubble, or when a pair of plain quotes wraps the whole bubble. Before, each mark at an edge went one
# by one: "《雨に揺れる》？…" went out as "雨に揺れる》？…", and "…标着「已下架」" as "…标着「已下架".
_QUOTE_PAIRS = {"“": "”", "‘": "’", "「": "」", "『": "』", "《": "》", '"': '"', "'": "'"}
_QUOTE_CLOSERS = {closer: opener for opener, closer in _QUOTE_PAIRS.items()}
_QUOTE_MARKS = _QUOTE_PAIRS.keys() | _QUOTE_CLOSERS.keys()
# The pairs that a model puts around a whole bubble as quotes; a title mark (《》) or 「」 stays.
_WRAP_QUOTES = ("“", "‘", '"', "'")


def strip_quote_edges(text: str) -> str:
    """Remove orphan marks and plain quotes around the whole bubble. Keep titles and quoted words."""
    text = text.strip(" ")
    if not text or (text[0] not in _QUOTE_MARKS and text[-1] not in _QUOTE_MARKS):
        return text
    if text[0] not in _WRAP_QUOTES and _QUOTE_PAIRS.get(text[0]) == text[-1]:
        return text

    start, end = 0, len(text)
    counts: dict[str, int] = {}

    def count(mark: str) -> int:
        if mark not in counts:
            n = text.count(mark, start, end)
            if mark in "'’":
                # Only marks and spaces leave the edges. Apostrophes inside words stay inside words.
                i = text.find(mark, start + 1, end - 1)
                while i != -1:
                    if text[i - 1].isalpha() and text[i + 1].isalpha():
                        n -= 1
                    i = text.find(mark, i + 1, end - 1)
            counts[mark] = n
        return counts[mark]

    def orphan(mark: str, pairs: dict[str, str]) -> bool:
        if mark not in _QUOTE_MARKS:
            return False
        partner = pairs.get(mark)
        if partner == mark:
            return count(mark) % 2 == 1
        return partner is None or count(partner) == 0

    while start < end:
        first, last = text[start], text[end - 1]
        if first in _WRAP_QUOTES and last == _QUOTE_PAIRS[first] and (
            count(first) == 2 if first == last else count(first) == count(last) == 1
        ):
            counts[first] = counts[last] = 0
            start += 1
            end -= 1
        elif orphan(first, _QUOTE_PAIRS):
            if first in counts:
                counts[first] -= 1
            start += 1
        elif orphan(last, _QUOTE_CLOSERS):
            if last in counts:
                counts[last] -= 1
            end -= 1
        else:
            break
        while start < end and text[start] == " ":
            start += 1
        while start < end and text[end - 1] == " ":
            end -= 1
    return text[start:end]


_LEAD_SIGN_RE = re.compile(r"[ ，,、:：—·]*(-(?=\d)(?!\d{1,3}[.、)）](?!\d))|--(?=[a-z]))")


def _strip_edges(text: str, chars: str) -> str:
    """`text.strip(chars)`, but an emoticon such as `-_-` at the start or the end, or `:)` at the start, stays whole.

    Before, `-_-` alone went out as `_`, and `行吧 -_-` as `行吧 -_`. The minus of a number (`-5`) and the two of an
    option (`--help`) stay too; a dash and a space start an item of a list.
    """
    body = text.strip(" ")
    lead = _LEAD_EMOTICON_RE.match(body)
    trail = _TRAIL_EMOTICON_RE.search(body)
    if lead and trail and trail.start() < lead.end():
        return body
    start = lead.group(0) if lead else ""
    end = trail.group(0) if trail else ""
    middle = body[len(start) : len(body) - len(end)]
    if not start:
        signed = _LEAD_SIGN_RE.match(middle)
        middle = middle[signed.start(1):] if signed else middle.lstrip(chars)
    if not end:
        middle = middle.rstrip(chars)
    return start + middle + end


_MORNING_WORD_RE = re.compile(r"早上好|早安|大家早|早[呀啊哇]")
_GREETING_TAIL = "呀啊哇哦喔噢吖喵"


def _greeting_re(names: Iterable[str]) -> re.Pattern[str]:
    """A greeting at the start of a clause, alone or with the member that it is for (大家, 各位, 主人 or one of `names`).

    The end of the clause, one of these members or a particle follows it. In other places the same characters are no
    greeting: `早上好像要下雨`, `大家早点睡`, `我早安排好了`, `好早呀`, `跟我说早上好`, `“早上好”`. They went out with
    another time of day. A name of one character does not count: it can be a word (`早上好冷`).
    """
    members = {"大家", "各位", "主人", *(name.strip() for name in names if name and len(name.strip()) > 1)}
    who = "|".join(map(re.escape, sorted(members, key=len, reverse=True)))
    return re.compile(
        rf"(?<![{_CJK}“‘「『\"'])(?P<lead>[嗨嘿哈喽喂嗯哦噢诶欸哎呀啊]{{0,4}}(?:{who})?)"
        rf"(?P<words>(?:(?:早上好|早安|晚上好|大家早|早(?=[呀啊哇]))[{_GREETING_TAIL}]{{0,3}})+)"
        rf"(?=\Z|[^{_CJK}]|{who}|(?<=[{_GREETING_TAIL}]))"
    )


def sanitize_greeting_time(text: str, hour: int = -1, names: Iterable[str] = ()) -> str:
    """根据真实当前小时纠偏不合时宜的机械复读问候词（防止大模型在下午或深夜照抄历史消息问「早上好」）。"""
    morning = hour >= 12 and _MORNING_WORD_RE.search(text)
    evening = 6 <= hour < 18 and "晚上好" in text
    if not (morning or evening):
        return text

    def at_this_hour(match: re.Match) -> str:
        words = match["words"]
        # Greeting calibration: remove morning greeting clusters generated after 12:00.
        if hour >= 12:
            words = _MORNING_WORD_RE.sub("晚上好" if hour >= 18 else ("下午好" if hour >= 13 else "中午好"), words)
        # Greeting calibration: remove evening greetings generated between 06:00 and 17:00.
        if 6 <= hour < 18:
            words = words.replace("晚上好", "中午好" if 11 <= hour < 14 else ("下午好" if hour >= 14 else "早上好"))
        return match["lead"] + words

    return _greeting_re(names).sub(at_this_hour, text)


# A short aside in full-width brackets is part of how she talks: （笑）,
# （叹气）, （气鼓鼓）, （小声）, or an empty （）. Up to 4 CJK characters, no colon,
# no thinking label and no action word. A longer bracket, such as
# （翻了个白眼）, is a stage direction and is removed. 笑 and 叹气 stay action
# words, as in （笑着摇头）, but （笑） and （叹气） alone are asides.
_ASIDE_RE = re.compile(
    r"（(?:笑[~～]{0,3}|叹气[~～]{0,2}|(?![^）]*(?:心理|内心|思考|分析|推测|推断|回复|注意|动作|白眼|叹气|撇嘴|笑))"
    r"[\u4e00-\u9fff…~～]{0,4})）"
)
# These asides in half-width brackets, such as 转晕了没(笑), are written as
# （笑）. Other short half-width brackets, such as (水果) or (点头), are
# removed. They may follow a letter or digit, as in 666(笑) or OK(笑); not
# "_", "]" or "()" (code such as f()(笑), a Markdown link target), nor a URL.
_HALF_ASIDE_RE = re.compile(r"(?<![_\]])(?<!\(\))\(((?:笑|哭|逃|草)[~～]{0,3}|(?:叹气|小声)[~～]{0,2})\)")
# A URL is its scheme and the ASCII text after it.
_URL_SPAN_RE = re.compile(r"https?://[!-~]+", re.IGNORECASE)


def _full_width_asides(text: str) -> str:
    """Write each listed half-width aside, such as (笑), as （笑）."""
    if "(" not in text:
        return text
    urls = [m.span() for m in _URL_SPAN_RE.finditer(text)]

    def _convert(match: re.Match) -> str:
        if any(start <= match.start() < end for start, end in urls):
            return match.group(0)
        return f"（{match.group(1)}）"

    return _HALF_ASIDE_RE.sub(_convert, text)


# A price, a date or a time of hers in round brackets, right after a word: `一共 120(每人 40)`, `明天（周六）`, `See you (6 pm)`.
# The whole inside has one of these forms, so no plan or note of the model can be in it: a list of what must go never had all
# of them. A count is no detail: `（一共 3）` needs a unit, and a number alone can be a counter or an ID of the prompt.
_AMOUNT = r"\d{1,7}(?:[.,]\d{1,3}){0,2} ?[万千kK]?"
_MONEY = r"(?:元|块钱?|塊錢?|刀|円|日元|日圓|美元|欧元|歐元|港币|港幣|USD|EUR|JPY|CNY|RMB|dollars?|euros?|yen)"
_PRICE = (
    rf"(?:每人|人均|一人|1人|一个人|一個人|折后|折後|税込) ?{_AMOUNT} ?{_MONEY}?"
    rf"|(?:(?:每个|每個|一共|总共|總共|原价|原價|现价|現價) ?)?(?:{_AMOUNT} ?{_MONEY}|[¥￥$€£] ?{_AMOUNT})(?: ?(?:each|per person))?"
    r"|\d{1,7} (?:each|per person)"
)
_DAY = (
    r"(?:\d{4} ?年 ?)?\d{1,2} ?月 ?\d{1,2} ?[日号號]|\d{1,2} ?[日号號]|(?:这|這|下|上|本)?(?:周|週|星期|礼拜|禮拜)[一二三四五六日天末]|[月火水木金土日]曜日?|(?<=日[(（])[月火水木金土日]"
    r"|(?:this |next |last )?(?:mon|tues|wednes|thurs|fri|satur|sun)day"
    r"|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.? \d{1,2}(?:st|nd|rd|th)?"
)
_CLOCK = (
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|今晚|明晚|午前|午後|朝|夜|at |after |before |around |by )? ?"
    r"(?:\d{1,2}[:：]\d{2}|\d{1,2} ?(?:[点點]半?|時半?)|\d{1,2}(?:[:.]\d{2})? ?[ap]\.?m\.?)(?: ?(?:前|后|後|左右|开始|開始|起|まで|から|頃|ごろ|くらい|ぐらい))?"
)
_DETAIL_PART = rf"(?:{_PRICE}|{_DAY}|{_CLOCK})"
# An ordinary word in parentheses can be a stage direction, also with a hyphen or a slash: (half-asleep), (sigh/shrug).
# So a calculation has only numbers and single letters, and a unit needs its number.
_INDEX_RE = re.compile(r"(?<=[a-zA-Z_])\[\d{1,9}\]")
_OPERAND = r"(?:[A-Za-z_][A-Za-z_0-9]{0,23}|\d{1,10}(?:\.\d{1,6})?)"
_TERM = r"(?:[A-Za-z](?![A-Za-z])|\d{1,10}(?:\.\d{1,6})?)"
_UNIT = r"(?:[mkcμ]?m[²³]?|[mk]?g|[mk]?L|[km]?m/[sh]|km/h|ms|s|min|h|Hz|kHz|MHz|GB|MB|°[CF]|米|千米|公里|厘米|毫米|公斤|千克|克|毫升|升|秒|小时|小時)"
_ARGUMENT = (
    rf"(?<=[a-zA-Z])\([a-zA-Z]\)|{_INDEX_RE.pattern}|(?<=[a-zA-Z_])(?:\(\)|\[\])|"
    rf"(?<![a-zA-Z0-9_])(?:(?:len|max|min|range|abs|sqrt|sin|cos)\({_OPERAND}|[A-Za-z]\({_TERM})\)|"
    rf"\( *{_TERM}(?: *[+*/^×÷-] *{_TERM}){{1,5}} *\)|"
    rf"(?<=[\w」”》]) ?[(（](?:(?:19|20)\d{{2}}年?|\d{{1,9}}(?:\.\d{{1,6}})? ?{_UNIT})[)）]"
)
_DETAIL_RE = re.compile(
    rf"{_ARGUMENT}|"
    rf"(?<=[\w」”》%\ue001]) ?[(（](?:大概|大约|大約|约|約|about |たぶん)? ?{_DETAIL_PART}(?: ?[,，~～—–-]? ?{_DETAIL_PART}){{0,2}}[)）]", re.IGNORECASE,
)


def _put_for_details(text: str, put: Callable[[re.Match], str]) -> str:
    """`text` with `put` in the place of each detail in brackets (_DETAIL_RE). One inside another bracket stays as it is: it is a
    part of a plan or a note, also when that bracket has no end or is long."""
    opened = read = 0

    def one(found: re.Match) -> str:
        nonlocal opened, read
        for mark in text[read:found.start()]:
            if mark in _BRACKETS:
                opened += 1
            elif mark in _BRACKETS.values():
                opened = max(0, opened - 1)
        read = found.end()
        return found.group() if opened else put(found)

    return _DETAIL_RE.sub(one, text)


_ASIDE_SLOT = "\ue000{}\ue001"


def _letters(text: str) -> int:
    return sum(char.isalnum() for char in text)


def _clean_segment(
    raw: str, *, max_sentences: int = 0, hour: int = -1, names: Iterable[str] = (),
    changes: list[str] | None = None,
) -> str:
    """One bubble, cleaned. `names`: a name of these and a colon at the start is removed. `changes` (if given)
    gets each change of her words (`parse_reply`)."""
    before = len(changes or ())
    text = _mark_sad_faces(raw.strip())
    # A reply prefix or a name inside a 「…」 around the whole bubble goes with the marks.
    if len(text) >= 2 and (text[0], text[-1]) in (("「", "」"), ("『", "』")):
        inner = text[1:-1].strip()
        if _REPLY_PREFIX_RE.match(inner) or _BARE_REPLY_PREFIX_RE.match(inner) or (names and _name_prefix(inner, names) != inner):
            text = inner
    # The marks of a copied `"Yuki Mio"：` belong to the name: the edge rule took them for the marks of the bubble.
    bare = _name_prefix(text, names) if names and text[:1] in ('"', "“") else text
    if bare == text:
        text = strip_quote_edges(text)
        text = _REPLY_PREFIX_RE.sub("", text)
        text = _BARE_REPLY_PREFIX_RE.sub("", text)
        bare = _name_prefix(text, names) if names else text
    if bare != text:
        if changes is not None and not _ROLE_PREFIX_RE.match(text):
            # The short-label pattern removed such a name before this change, with no line.
            changes.append("name_prefix")
        # One label is removed, as before: what follows the name is her text (`Nami：提醒：...`).
        text = bare
    elif not names:
        # With no names from the caller, a short label and a colon is taken for a role (`Nami：`). With names
        # (a reply), only a name goes: `结论：不行` is her text and keeps its first word.
        cut = _ROLE_PREFIX_RE.sub("", text)
        if cut != text and changes is not None:
            changes.append("role_prefix")
        text = cut
    text = _LINE_TAG_RE.sub("", text)
    text = _QUOTE_MARK_RE.sub("", text)
    text = text.replace("\r", "")
    # Up to here, what goes is the form of a history line and no word of hers.
    letters = _letters(text)
    asides: list[str] = []

    def _keep_aside(match: re.Match) -> str:
        asides.append(match.group(0))
        return _ASIDE_SLOT.format(len(asides) - 1)

    # A face keeps its own brackets; it is taken out before the half-width asides become full-width.
    text = _FACE_RE.sub(_keep_aside, text)
    text = _ASIDE_RE.sub(_keep_aside, _full_width_asides(text))
    text = _put_for_details(text, _keep_aside)
    for _ in range(3):
        prev = text
        text = _BRACKET_ACTION_RE.sub("", text)
        text = _EMPTY_BRACKETS_RE.sub("", text)
        if text == prev:
            break
        if changes is not None and "bracket" not in changes:
            changes.append("bracket")
    for index, aside in enumerate(asides):
        text = text.replace(_ASIDE_SLOT.format(index), aside)
    cut = _DANGLING_BRACKET_RE.sub("", text)
    # An open bracket with no close at the end is taken for a cut aside (`好的（小声`). A bubble that is only
    # such a text is her words (`（草这也行`), so it is not emptied; each cut is a change.
    if cut != text and cut.strip():
        if changes is not None:
            changes.append("dangling_bracket")
        text = cut
    text = _SOFT_LAUGH_RE.sub("（", text)
    text = _strip_emoji_tags(text)
    text = _MD_STRIKE_RE.sub(r"\1", text)
    text = _MD_CODE_RE.sub(r"\1", text)
    text = _MD_RE.sub(r"\g<product>", text)
    text = _MD_ITALIC_RE.sub(r"\1", text)
    text = _strip_tags(text)
    changes = [] if changes is None else changes
    # A loss that no rule above names: the number of letters and digits that went with the marks.
    if len(changes) == before and (lost := letters - _letters(text)) > 0:
        changes.append(f"removed:{lost}")
    text, tells = _AI_TELL_RE.subn("", text)
    if tells:
        changes.append("ai_tell")
    greeted = sanitize_greeting_time(text, hour, names).strip()
    if greeted != text.strip():
        changes.append("greeting")
    text = _cap_sentences(greeted, max_sentences)
    if left := reply_units(greeted[len(text):]):
        changes.append(f"sentence_cap:{left}")
    return _tidy_finish(text).replace(_SAD_BRACKET, "(")


def _bigrams(text: str) -> set[str]:
    """Character bigrams, ignoring punctuation, for a cheap similarity test."""
    # An aside counts by its words, not its brackets, so 嗯（笑） and 对（笑） are
    # not alike, while （气鼓鼓） and （气鼓鼓） still are.
    # A detail in brackets does not count: the bubble after it can say the same price. A time such as (12:30) is a face for
    # _FACE_RE and counts, as each face: two bubbles with other times are not alike.
    words = _put_for_details(text, lambda m: m.group() if _FACE_RE.fullmatch(m.group().strip()) else "")
    words = _ASIDE_RE.sub(lambda m: m.group(0)[1:-1], words)
    compact = re.sub(r"[\s，,。.！!？?、~·…「」“”\"']", "", words)
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


# The marks around an address that are no words of hers: an address with only these is the address alone. An emoji is hers.
_ADDRESS_MARKS = ".,!?;:()<>[]{}*'\"`/~…。，！？；：（）《》【】"
_WHITESPACE = " \t\r\n\u3000"


class _SeenPieces:
    """Only pieces with a shared bigram can reach the overlap threshold."""

    def __init__(self) -> None:
        self.sizes: list[int] = []
        self.positions: dict[tuple[str, ...], dict[str, list[int]]] = {}
        self.marks: set[str] = set()
        self.addresses: set[str] = set()

    def repeated(self, text: str) -> bool:
        # A long address is most of the characters of its bubble, so two pages of one site were alike, and so were two
        # bubbles with one address and different words. A new address is new; with no new one, her words decide.
        addresses = {found.split("://", 1)[1].rstrip(_ADDRESS_MARKS) for found in _URL_SPAN_RE.findall(text)}
        new = bool(addresses - self.addresses)
        self.addresses |= addresses
        if not addresses or _is_markdown_table_row(text):
            return self._alike(text)
        words = _URL_SPAN_RE.sub(" ", text)
        return (self._alike(words) or not words.strip(_ADDRESS_MARKS + _WHITESPACE)) and not new

    def _alike(self, text: str) -> bool:
        # Two rows of a table share the bars and often a cell, so only the same row again is a repeat.
        row = _is_markdown_table_row(text)
        grams = set() if row else _bigrams(text)
        if not grams:
            mark = "".join(text.split()) if row else text.strip()
            if mark and mark in self.marks:
                return True
            self.marks.add(mark)
            return False
        # Keep the usual overlap test inside each argument list. Different arguments change the answer.
        positions = self.positions.setdefault(tuple(re.findall(_ARGUMENT, text)), {})
        counts: dict[int, int] = {}
        for gram in grams:
            for i in positions.get(gram, ()):
                counts[i] = counts.get(i, 0) + 1
                if 3 * counts[i] >= len(grams) + self.sizes[i]:
                    return True
        for gram in grams:
            positions.setdefault(gram, []).append(len(self.sizes))
        self.sizes.append(len(grams))
        return False


# Insert spacing between CJK characters and ASCII text (Pangu spacing) without external dependencies.
_CJK = (
    "\u2e80-\u2eff\u2f00-\u2fdf\u3040-\u309f\u30a0-\u30ff"
    "\u3100-\u312f\u3200-\u32ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
)
_PANGU_LEFT = re.compile(rf"([{_CJK}])([A-Za-z0-9`])")
_PANGU_RIGHT = re.compile(rf"([A-Za-z0-9`])([{_CJK}])")


# URLs need no shielding: one holds no CJK, so neither rule below can fire
# inside it, and any space added beside a URL lands outside it.
def pangu(text: str) -> str:
    """在 CJK 与半角英数间插入空格（盘古之白）；幂等设计避免流式重复插入。"""
    if not text:
        return text
    out = _PANGU_LEFT.sub(r"\1 \2", text)
    return _PANGU_RIGHT.sub(r"\1 \2", out)


# Calculate semantic units counting characters for CJK and words for English for threshold gates.
_UNIT_RE = re.compile(rf"[{_CJK}]|[A-Za-z0-9]+(?:[-'’][A-Za-z0-9]+)*")


def reply_units(text: str) -> int:
    """中文按字、英文按词折算出来的回复长度。"""
    return len(_UNIT_RE.findall(text or ""))


# The most characters of one bubble, for the split, the cut and a merge.
_BUBBLE_MAX_CHARS = 200
_PANGU_SPACE_RE = re.compile(rf"(?<=[{_CJK}]) (?=[A-Za-z0-9`])|(?<=[A-Za-z0-9`]) (?=[{_CJK}])")
# Where a long chunk splits, the best mark first: the end of a sentence, a pause, then a space. With no space and no
# Latin full stop in this list, an English text of 274 characters lost its last 74.
_SPLIT_MARKS = ("。", "！", "？", ". ", "! ", "? ", "；", "; ", "…", "，", "、", ",", "!", " ")


def _too_long(text: str) -> bool:
    """True if `text` has more characters than a bubble can have. The spaces that `pangu` writes do not count: they
    made a bubble of 182 characters too long, and the bubble limit then left out its end."""
    return len(text) > _BUBBLE_MAX_CHARS and len(_PANGU_SPACE_RE.sub("", text)) > _BUBBLE_MAX_CHARS


def _split_long_chunk(chunk: str) -> list[str]:
    """The parts of a chunk that is too long for one bubble: it splits after a mark or a space, between characters 100
    and 200 if it can. A part with no such place stays too long (`_finish_bubble` cuts it)."""
    parts: list[str] = []
    remain = chunk
    while _too_long(remain):
        found = (remain.rfind(mark, start, _BUBBLE_MAX_CHARS) for start in (100, 1) for mark in _SPLIT_MARKS)
        at = next((index for index in found if index > 0), 0)
        if not at:
            break
        parts.append(remain[: at + 1].strip())
        remain = remain[at + 1 :].strip()
    return [part for part in (*parts, remain) if part]


def _finish_bubble(text: str, changes: list[str] | None = None) -> str:
    """The text of one bubble with its spaces. Text with no place to split is cut at the limit."""
    text = pangu(text)
    if _too_long(text):
        if changes is not None:
            changes.append(f"cut:{len(text) - _BUBBLE_MAX_CHARS}")
        text = text[:_BUBBLE_MAX_CHARS].rstrip("，,、 ") + "…"
    return text


_ORPHAN_CODE_LANGS = frozenset(
    {
        "python",
        "py",
        "bash",
        "sh",
        "shell",
        "json",
        "javascript",
        "js",
        "typescript",
        "ts",
        "cpp",
        "c",
        "csharp",
        "cs",
        "sql",
        "html",
        "css",
        "yaml",
        "yml",
        "rust",
        "go",
        "java",
    }
)


def said_thought(raw: str) -> int:
    """The thought id in [[thought:ID]], or 0."""
    match = _THOUGHT_DIRECTIVE_RE.search(raw or "")
    return int(match.group(1)) if match else 0


def _strip_persona_note(chunk: str) -> str | None:
    """The chunk without a note on her persona at its start, or None if it has no such note."""
    found = _PERSONA_NOTE_RE.match(chunk)
    if found is None:
        return None
    rest = chunk[found.end():]
    while rest and (clause := _STYLE_CLAUSE_RE.match(rest)) is not None and clause.end():
        rest = rest[clause.end():]
    return rest.lstrip()


def _plans_a_reply(line: str, bot_name: str) -> bool:
    """True if a line talks about how to answer, not to the group.

    A note on her persona at the start is a plan only when nothing that talks to the group follows
    it on the line; else `drop_reasoning_lines` removes only the note.
    """
    rest = _strip_persona_note(line)
    if rest is not None:
        if not rest.strip():
            return True
        line = rest
    name = re.escape(bot_name) if bot_name else ""
    if name and re.search(rf"{name}(?:作为|可以|应该|需要|打算|准备)", line):
        return True
    return _PLANNING_RE.search(line) is not None


def is_reasoning_leak(raw: str, bot_name: str = "") -> bool:
    """True if the model wrote its plan as plain text, with no tag for the other filters.

    The chunks are the bubbles of `_SEGMENT_SPLIT_RE`, as in the stream (`stream_reader`).
    """
    return any(_plans_a_reply(chunk, bot_name) for chunk in _SEGMENT_SPLIT_RE.split(raw or ""))


def drop_reasoning_lines(raw: str, bot_name: str = "") -> str:
    """Keep only the chunks that talk to the group, and remove a note on her persona from their start.

    The chunks are those of `bubble_spans`; the separators between the kept chunks stay. A closed note in brackets
    does not make its chunk a plan: the parse removes the note.
    """
    text = raw or ""
    spans = bubble_spans(text)
    pieces: list[str] = []
    for index, (start, end) in enumerate(spans):
        chunk = text[start:end]
        words = _strip_notes(chunk)
        if _plans_a_reply(words, bot_name):
            continue
        rest = _strip_persona_note(words)
        if rest is not None:
            chunk = chunk[: len(chunk) - len(chunk.lstrip())] + rest
        if pieces:
            pieces.append(text[spans[index - 1][1]:start])
        pieces.append(chunk)
    return "".join(pieces)


def wake_hours(raw: str) -> float | None:
    """Hours from a [[wake 3h]] directive, or None without one."""
    hours = []
    for body in _WAKE_DIRECTIVE_RE.findall(raw or ""):
        found = _WAKE_VALUE_RE.search(body)
        if found:
            hours.append(float(found.group(1)) / (60 if found.group(2) else 1))
    return max(hours) if hours else None


def is_pass(raw: str) -> bool:
    """True if the model chose silence. [[pass]] wins over any text next to it."""
    return _PASS_DIRECTIVE_RE.search(raw or "") is not None


_LINE_TAG_CAPTURE_RE = re.compile(r"^\s*(?:#\s*(\d{1,12})\s*[)）]?|(\d{3,12})\s*[)）])\s*")
_REPLY_PREFIX_CAPTURE_RE = re.compile(
    r"^\s*[（(]\s*回复\s*([^：:\n]{1,32}?)\s*[:：]\s*([^）)\n]*)[）)]\s*"
)


@dataclass
class _Bubble:
    """One bubble of a parsed reply, with the quote ID and the reply prefix of its chunk."""

    text: str
    quote_id: int = 0
    prefix: tuple[str, str] = ("", "")
    linked: bool = False
    line_mark: bool = False  # A bare [[reply:n]] names a batch line, not a history index.


def _take_bubble_tags(text: str, link_id: str) -> tuple[str, list[tuple[int, int]], int | None]:
    """Replace tags by spaces. Keep the positions of the quotes and the selected page in that same text."""
    out: list[str] = []
    marks: list[tuple[int, int]] = []
    link_at = None
    size = 0
    last = 0
    for found in _ANY_DIRECTIVE_RE.finditer(text):
        before = text[last : found.start()]
        # Tags with nothing between them share one space: two spaces beside a double bar hide the separator.
        if last and not before:
            out.pop()
            size -= 1
        out += before, " "
        size += len(before)
        if quote := _QUOTE_DIRECTIVE_RE.fullmatch(found.group()):
            mid = int(quote.group(2))
            marks.append((size, mid if quote.group(1) else -mid))
        elif link_id and link_at is None and (link := LINK_DIRECTIVE_RE.fullmatch(found.group())) and link[1].strip().lower() == link_id:
            link_at = size
        last = found.end()
        size += 1
    out.append(text[last:])
    text = "".join(out)
    hidden = text.find(_LINK_NOTE_SLOT)
    if hidden >= 0 and (link_at is None or hidden < link_at):
        link_at = hidden
    return text.replace(_LINK_NOTE_SLOT, _NOTE_SLOT), marks, link_at


def bubble_spans(text: str, *, actions: bool = True) -> list[tuple[int, int]]:
    """The (start, end) of each chunk between the separators (`_SEGMENT_SPLIT_RE`): the bubbles as she wrote them. A
    separator inside a closed note of the model to itself does not count (`_note_spans`)."""
    notes = [(start, end) for start, end, closed in reversed(_note_spans(text, actions=actions)) if closed]
    spans: list[tuple[int, int]] = []
    start = 0
    for left, right in _separators(text):
        while notes and notes[-1][1] <= left:
            notes.pop()
        if notes and notes[-1][0] < left:
            continue
        spans.append((start, left))
        start = right
    spans.append((start, len(text)))
    return spans


def _chunk_of_mark(text: str, spans: list[tuple[int, int]], pos: int, *, page: bool = False) -> int | None:
    """The chunk of a quote or page after all tags became spaces, or None.

    A tag at the start of a line belongs to the chunk that it starts: the chunk around it with only
    spaces before it (a removed directive or an indent), else the next chunk. A tag on the last line
    with no words after it belongs to no chunk. A tag in a line belongs to the chunk around it; if
    a separator took its space, to the chunk before.
    """
    lead = text[text.rfind("\n", 0, pos) + 1:pos].rstrip()
    at_start = not lead or any(left[1] < pos <= right[0] for left, right in pairwise(spans))
    if page and at_start:
        # A page on a line of its own goes with the preceding words.
        at_start = bool(text[pos:].partition("\n")[0].strip())
    if at_start:
        for index, (start, end) in enumerate(spans):
            if start >= pos or (start <= pos <= end and not text[start:pos].strip()):
                return index
    for index in range(len(spans) - 1, -1, -1):
        start, end = spans[index]
        if start <= pos:
            if at_start and not text[pos:end].strip():
                return None
            return index
    return 0


# These marks belong to the word or the number beside them, so they do not end or start a sentence.
_WORD_END_MARKS = frozenset("%‰℃℉°$€£¥￥+＋#”’」』》")
_WORD_START_MARKS = frozenset("$€£¥￥#“‘「『《")
_CJK_CHAR = re.compile(rf"[{_CJK}]")
_URL_AT_END_RE = re.compile(r"https?://\S+\Z", re.IGNORECASE)


def _join_bubbles(left: str, right: str) -> str:
    """One bubble from two: a comma, or a space if both bubbles are Latin text.

    A line break after a page address: Telegram takes a comma and the Chinese text after it for a part of the address.
    No comma after a bubble that ends with a punctuation mark, or before one that starts with one. A unit, a quoted
    word or a title is not such a mark: "65%" and "主要是便宜" get a comma.
    """
    end, start = left[-1:], right[:1]
    words = (end.isalnum() or end in _WORD_END_MARKS) and (start.isalnum() or start in _WORD_START_MARKS)
    if _URL_AT_END_RE.search(left):
        sep = "\n"
    elif end.isascii() and start.isascii() and not (words and _CJK_CHAR.search(left + right)):
        sep = "" if end.isspace() else " "
    elif words:
        sep = "，"
    else:
        sep = ""
    return pangu(left + sep + right)


def _quotes_clash(first: _Bubble, second: _Bubble) -> bool:
    """True if both bubbles quote a message (or have a reply prefix), and not the same one."""
    ids = first.quote_id and second.quote_id and first.quote_id != second.quote_id
    prefixes = any(first.prefix) and any(second.prefix) and first.prefix != second.prefix
    return bool(ids or prefixes)


def _moves_first(first: _Bubble, second: _Bubble, first_target: int) -> bool:
    """True if a merge of bubble 1 (`first`) with `second` gives bubble 1 a target that it did not have.

    Bubble 1 with no quote ID has `first_target` (the main anchor; 0: none).
    """
    if first.quote_id:
        return False
    if any(second.prefix) and not any(first.prefix):
        return True
    return bool(second.quote_id) and second.quote_id != first_target


def _target_runs(bubbles: list[_Bubble], first_target: int) -> int:
    """The fewest bubbles that keep each answer to a different target apart (each with its own target).

    Bubbles with no quote ID and no reply prefix can merge with a neighbour; bubble 1 with no quote ID has
    `first_target`.
    """
    if not bubbles:
        return 0
    head = bubbles[0]
    targeted = head.quote_id or any(head.prefix)
    rep: _Bubble | None = head if targeted else (_Bubble("", first_target) if first_target else None)
    runs = 1
    for bubble in bubbles[1:]:
        if not (bubble.quote_id or any(bubble.prefix)):
            continue
        if rep is None or _quotes_clash(rep, bubble):
            runs += 1
        rep = bubble
    return runs


def _fit_bubbles(
    bubbles: list[_Bubble], limit: int, *, first_target: int | None = None, leave_out: bool = True,
) -> tuple[list[_Bubble], int, int]:
    """Make the bubbles `limit` or fewer, and keep her words. Return (bubbles, merged, left out).

    First merge two neighbouring bubbles: the pair with the fewest characters, the first such
    pair from the start. A pair of two bubbles that quote different messages (or have different
    reply prefixes) merges only when no other pair can; then the first quote stays. After that,
    the last bubble (the end of her answer) is merged only when no other pair can merge. A merge
    must not make a bubble longer than 200 characters. Only when no pair can merge is a bubble
    left out: of three or more, the shortest one that is not the first or the last (2026-11-11:
    the 6th of 6 bubbles was the answer, and it was left out); of two, the shorter one, also when
    it is the last (with the same length, the first). With `leave_out` false, no bubble is left
    out, and more than `limit` bubbles can stay.

    With a `first_target` (the bubble limit of the gate), a merge must not give bubble 1 a target
    that it did not have (`_moves_first`): such a pair counts as a pair of two different quotes,
    and if it merges, bubble 1 keeps its target.
    """
    limit = max(1, limit)
    bubbles = list(bubbles)
    merged = left_out = 0

    def clash(i: int) -> bool:
        if _quotes_clash(bubbles[i], bubbles[i + 1]):
            return True
        return first_target is not None and i == 0 and _moves_first(bubbles[0], bubbles[1], first_target)

    if len(bubbles) <= limit:
        return bubbles, 0, 0

    def rank(i: int) -> tuple[bool, bool, int]:
        first, second = bubbles[i], bubbles[i + 1]
        if _too_long(_join_bubbles(first.text, second.text)):
            return blocked
        return clash(i), i == len(bubbles) - 2, len(first.text) + len(second.text)

    blocked = (True, True, _BUBBLE_MAX_CHARS + 1)
    ranks = [rank(i) for i in range(len(bubbles) - 1)]
    while len(bubbles) > limit:
        best = min(ranks)
        if best != blocked:
            i = ranks.index(best)
            first, second = bubbles[i], bubbles[i + 1]
            if first_target is not None and i == 0 and _moves_first(first, second, first_target):
                joined = _Bubble(_join_bubbles(first.text, second.text), first.quote_id, first.prefix)
            else:
                joined = _Bubble(
                    _join_bubbles(first.text, second.text),
                    first.quote_id or second.quote_id,
                    first.prefix if any(first.prefix) else second.prefix,
                )
            joined.line_mark = first.line_mark if first.quote_id else second.line_mark
            joined.linked = first.linked or second.linked
            bubbles[i : i + 2] = [joined]
            merged += 1
        elif not leave_out:
            break
        else:
            if len(bubbles) == 2:
                i = 0 if len(bubbles[0].text) <= len(bubbles[1].text) else 1
            else:
                i = min(range(1, len(bubbles) - 1), key=lambda index: (len(bubbles[index].text), index))
            if bubbles[i].linked:
                bubbles[i - 1 if i else 1].linked = True
            del bubbles[i]
            left_out += 1
        if len(bubbles) > limit:
            del ranks[i]
            for index in (i - 1, i):
                if 0 <= index < len(ranks):
                    ranks[index] = rank(index)
    return bubbles, merged, left_out


@dataclass(frozen=True)
class Fitted:
    """The result of `fit_bubbles`: the bubbles, the limit that was used, and the counts."""

    texts: list[str]
    quote_ids: list[int]
    prefixes: list[tuple[str, str]]
    limit: int
    merged: int
    left_out: int
    link_index: int = -1


def fit_bubbles(
    texts: list[str],
    quote_ids: list[int],
    limit: int,
    *,
    most: int = 0,
    first_target: int = 0,
    prefixes: list[tuple[str, str]] | None = None,
    leave_out: bool = True,
    link_index: int = -1,
) -> Fitted:
    """`_fit_bubbles` for the bubble limit of the gate, after the parse.

    The limit of the parse and the limit of the gate follow one rule: merge before a bubble is left
    out. Bubbles to different targets do not merge: when they need more bubbles than `limit`, the
    limit goes up to the number of them (`_target_runs`), `most` or less. A merge does not give
    bubble 1 a target that it did not have (`first_target` is the main anchor).
    """
    ids = list(quote_ids) + [0] * (len(texts) - len(quote_ids))
    heads = list(prefixes or []) + [("", "")] * (len(texts) - len(prefixes or []))
    bubbles = [_Bubble(text, ids[i], tuple(heads[i]) if heads[i] else ("", ""), i == link_index) for i, text in enumerate(texts)]
    if most > limit:
        limit = max(limit, min(most, _target_runs(bubbles, first_target)))
    fitted, merged, left_out = _fit_bubbles(bubbles, limit, first_target=first_target, leave_out=leave_out)
    return Fitted(
        [bubble.text for bubble in fitted], [bubble.quote_id for bubble in fitted],
        [bubble.prefix for bubble in fitted], limit, merged, left_out,
        next((i for i, bubble in enumerate(fitted) if bubble.linked), -1),
    )


def _parse_bubbles(
    raw: str,
    *,
    max_segments: int,
    max_sentences: int,
    hour: int,
    changes: list[str] | None = None,
    names: Iterable[str] = (),
    whole_first: bool = False,
    link_id: str = "",
) -> tuple[list[_Bubble], list[str], bool]:
    """The one parse of a reply: (bubbles, emotion directives, wanted a reaction).

    `parse_reply` and `parse_reply_bubbles` read this
    result, so the quote ID of a bubble and the bubble cannot get out of step (2026-11-11: a lone
    `python` line before tagged bubbles moved each quote to the wrong bubble).
    """
    text = raw.strip()
    fenced = "```" in text
    # The client of the model took its thoughts out before (`ThoughtsInText`): a pair that is here is a pair.
    text = _UNCLOSED_TRAILING_THINKING_RE.sub("", without_thoughts(text, clean=True))
    # Some providers wrap the answer in a fenced block, or embed code fences inside.
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    text = re.sub(r"```[a-zA-Z]*\s*", "\n", text)
    text = re.sub(r"\s*```", "\n", text)

    emotions = _DIRECTIVE_RE.findall(text)
    wanted_reaction = _REACT_DIRECTIVE_RE.search(text) is not None
    text = _DIRECTIVE_RE.sub(" ", text)
    text = _REACT_DIRECTIVE_RE.sub(" ", text)
    text = _FELT_DIRECTIVE_RE.sub(" ", text)
    text = _PASS_DIRECTIVE_RE.sub(" ", text)
    text = _WAKE_DIRECTIVE_RE.sub(" ", text)
    # Only bubble tags need a position. Keep the same single space for each other directive.
    text = _ANY_DIRECTIVE_RE.sub(
        lambda m: m.group() if _QUOTE_DIRECTIVE_RE.fullmatch(m.group()) or LINK_DIRECTIVE_RE.fullmatch(m.group()) else " ", text,
    )
    # Strip dangling trailing directives before segment partitioning.
    text = _DANGLING_DIRECTIVE_RE.sub(" ", text)
    letters = _letters(text)
    text = _strip_notes(text.replace(_LINK_NOTE_SLOT, ""), _NOTE_SLOT, open_too=True, link_id=link_id)
    if changes is not None and (lost := letters - _letters(text)) > 0:
        changes.append(f"note:{lost}")
    text, marks, link_at = _take_bubble_tags(text, link_id)

    # The quote tags are now spaces. Do not reconsider a pair that contained a quote number.
    spans = bubble_spans(text, actions=False)
    linked_chunk = _chunk_of_mark(text, spans, link_at, page=True) if link_at is not None else None
    chunk_ids: list[int] = [0] * len(spans)
    for pos, quote_id in marks:
        index = _chunk_of_mark(text, spans, pos)
        if index is not None and quote_id and not chunk_ids[index]:
            chunk_ids[index] = quote_id

    seen: _SeenPieces | None = None
    bubbles: list[_Bubble] = []
    pending = 0
    for index, ((start, end), tagged) in enumerate(zip(spans, chunk_ids, strict=True)):
        # Removing a note can expose a broken tag at the end of this bubble.
        chunk = _DANGLING_DIRECTIVE_RE.sub(" ", text[start:end])
        block = _is_standalone_bracket_block(chunk)
        chunk = chunk.replace(_NOTE_SLOT, "")
        limit = 0 if whole_first and not bubbles else max_sentences
        quote_id = tagged or pending
        if not quote_id:
            line_tag = _LINE_TAG_CAPTURE_RE.match(chunk)
            if line_tag and int(line_tag.group(1) or line_tag.group(2) or 0) > 0:
                quote_id = int(line_tag.group(1) or line_tag.group(2))
        found_prefix = _REPLY_PREFIX_CAPTURE_RE.match(_LINE_TAG_RE.sub("", chunk))
        prefix = (found_prefix.group(1).strip(), found_prefix.group(2).strip()) if found_prefix else ("", "")
        first = True
        repeated = False
        subs = [] if block else _split_long_chunk(chunk)
        if block and changes is not None and _letters(chunk):
            changes.append("dropped:bracket")
        for sub in subs:
            if _is_standalone_bracket_block(sub):
                if changes is not None:
                    changes.append("dropped:bracket")
                continue
            clean = _clean_segment(sub, max_sentences=limit, hour=hour, names=names, changes=changes)
            if not clean:
                continue
            # The name of a language on a line of its own is left from a code block. With no block it can be her answer:
            # `go` or `python` alone went out as nothing.
            word = clean.lower()
            if word in _ORPHAN_CODE_LANGS and (fenced or (len(spans) > 1 and word not in ("go", "c"))):
                if changes is not None:
                    changes.append("dropped:language")
                continue
            piece = _finish_bubble(clean, changes)
            if bubbles and seen is None:
                seen = _SeenPieces()
                seen.repeated(bubbles[0].text)
            if seen is not None and seen.repeated(piece):
                # The model said the same thing twice; one of them is enough.
                if changes is not None:
                    changes.append("repeat")
                repeated = True
                continue
            bubbles.append(_Bubble(piece, abs(quote_id) if first else 0, prefix if first else ("", ""),
                                   line_mark=first and quote_id < 0))
            first = False
        if index == linked_chunk and bubbles:
            # A marker alone on the next line belongs to the preceding bubble.
            bubbles[-1].linked = True
        if not first:
            pending = 0
        elif tagged and not repeated:
            # A tag with no words of its own, as on a line by itself, goes to the next bubble.
            pending = tagged
    if link_id and bubbles and not any(b.linked for b in bubbles):
        bubbles[-1 if linked_chunk is None else 0].linked = True
    fitted, merged, left_out = _fit_bubbles(bubbles, max_segments)
    if changes is not None:
        if merged:
            changes.append(f"merged:{merged}")
        if left_out:
            changes.append(f"left_out:{left_out}")
    return fitted, emotions, wanted_reaction


def parse_reply(
    raw: str,
    *,
    max_segments: int = 5,
    sticker_enabled: bool = True,
    max_sentences: int = 0,
    hour: int = -1,
    changes: list[str] | None = None,
    names: Iterable[str] = (),
    whole_first: bool = False,
) -> tuple[list[str], str | None]:
    """Turn model output into (text segments, emotion directive).

    The parse can change text that she wrote: a bubble longer than 200 characters is cut, a
    bubble that repeats an earlier one is dropped, and with more bubbles than `max_segments`,
    neighbouring bubbles are merged (or, if a merge would be longer than 200 characters, a
    bubble that is not the last is left out). A sentence in the voice of an assistant is removed, a
    greeting gets the time of `hour`, and `max_sentences` cuts a bubble. With a `changes` list, each
    such change is added to it (`cut:<chars>`, `repeat`, `merged:<count>`, `left_out:<count>`, `ai_tell`,
    `greeting`, `sentence_cap:<words>`, `note:<letters>`, `removed:<letters>` for marks, `dropped:<reason>` for a bubble), so the caller can write a log line (AGENTS.md, "Logs"). The
    spaces that the parse adds between Chinese and Latin text do not count in the 200 characters.

    `names`: her names and the names of the members in the prompt. A bubble that starts with one
    of them and a colon (the form of a history line) loses that start, and `changes` gets
    `name_prefix`.

    `whole_first`: `max_sentences` does not cut the first bubble (the words under a voice message).
    """
    bubbles, emotion = parse_reply_bubbles(
        raw, max_segments=max_segments, sticker_enabled=sticker_enabled, max_sentences=max_sentences,
        hour=hour, changes=changes, names=names, whole_first=whole_first,
    )
    return [bubble.text for bubble in bubbles], emotion


def parse_reply_bubbles(
    raw: str,
    *,
    max_segments: int = 5,
    sticker_enabled: bool = True,
    max_sentences: int = 0,
    hour: int = -1,
    changes: list[str] | None = None,
    names: Iterable[str] = (),
    whole_first: bool = False,
    link_id: str = "",
) -> tuple[list[_Bubble], str | None]:
    """The bubbles of `parse_reply` with their quote IDs and reply prefixes, and the emotion, from one parse.

    Each bubble has `text` (the segment of `parse_reply`), `quote_id` (the ID from a [[reply:N]] tag in
    the chunk of the bubble, or from a line tag such as `#123)` at its start; 0 for none; a merged bubble
    has the ID of its first part that has one) and `prefix` (the reply prefix, author and quoted text,
    that the model copied at the start of the bubble). The reply path calls this function, so the answer
    of the model is parsed one time.
    `changes` and `whole_first` are as in `parse_reply`.
    """
    if not raw:
        return [], None
    bubbles, emotions, wanted_reaction = _parse_bubbles(
        raw, max_segments=max_segments, max_sentences=max_sentences, hour=hour, changes=changes,
        names=tuple(names), whole_first=whole_first, link_id=link_id,
    )

    emotion: str | None = None
    if sticker_enabled and emotions:
        raw_e = emotions[0].strip()
        emotion = normalize_emotion(raw_e) or raw_e or None

    if not bubbles and sticker_enabled and not wanted_reaction:
        # Model produced nothing but a directive, or nothing at all.
        emotion = emotion or default_emotion()
    return bubbles, emotion


def parse_felt(raw: str) -> str | None:
    """Return how the latest message aimed at her landed, if the model said so."""
    found = _FELT_DIRECTIVE_RE.search(raw or "")
    if not found:
        return None
    word = found.group(1).strip().lower()
    return word if word in FELT_IDS else None


def parse_quiet(raw: str) -> str | None:
    """Return the value of her [[quiet:...]] tag as she wrote it, or None when there is no tag."""
    found = _QUIET_DIRECTIVE_RE.search(raw or "")
    return found.group(1).strip() if found else None


def quiet_minutes(value: str | None) -> int | None:
    """Return the minutes of a [[quiet]] value, or None when it is not a whole number in range.

    Model output is untrusted (AGENTS.md rule 4): only 1 to 4 ASCII digits count, so `1e999`,
    `-5`, `30.5` and `null` give None.
    """
    if not value or not re.fullmatch(r"[0-9]{1,4}", value):
        return None
    minutes = int(value)
    return minutes if QUIET_MINUTES_MIN <= minutes <= QUIET_MINUTES_MAX else None


def parse_reaction(raw: str) -> str:
    """提取 [[回应:😂]] 指令中的 emoji，未提取到或不合法时返回空字符串。"""
    if not raw:
        return ""
    found = _REACT_DIRECTIVE_RE.search(raw)
    if not found:
        return ""
    return found.group(1).strip()


def parse_reaction_big(raw: str) -> bool:
    """解析 [[回应:😀|大]] 指令是否要求播放大号表情动画，缺省为普通尺寸。"""
    if not raw:
        return False
    found = _REACT_DIRECTIVE_RE.search(raw)
    return bool(found and found.group(2))


def parse_quote_ref(raw: str) -> tuple[int, str] | None:
    """解析回复指令目标并返回 (index, kind)；kind 为当前轮次 "line" 或历史 "history"。"""
    if not raw:
        return None
    found = _QUOTE_DIRECTIVE_RE.search(raw)
    if not found:
        return None
    index = int(found.group(2))
    if index < 1:
        return None
    return index, "history" if found.group(1) else "line"
