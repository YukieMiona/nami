"""The rules of her note at the end of a visit to her world, and of her words there.

Model output is untrusted (AGENTS.md rule 4). `clean_note` checks the note of a visit: a note that names a
thing that the record of the visit does not have (`unseen_things`), or that says that she did an action that
the record does not have as done (`said_done`, `done_kinds`), is not kept. `settle_wishes` and `keep_wish`
change her wishes after the note. `words_check` checks each text that she puts into her world. The words of
the things and of the verbs come from the engine (`app/world/names.py`). The worker of her visits is in
`app/world_time.py`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import world as engine
from .input_checks import is_injection_memory, thought_text_blocked
from .names import mentions_muted
from .near_text import alike
from .world.names import GAME_THINGS, NOT_DONE_EN, NOT_DONE_WORDS, ROOM_THINGS, SAME_KIND, VERBS
from .world.names import THINGS as WORLD_THINGS
from .world_facts import WISH_CHARS, one_line

# The limits of her note (clean_note).
DID_CHARS = 240
DID_LINES = 2
FELT_CHARS = 120
TELL_CHARS = 120
# A `next` that is a near copy of a wish that she keeps replaces that wish (a new time, the new wording).
# The values of the echo guard (app/near_text.py, handlers/compose.py): only a near-identical wording.
# A lower ratio cannot tell two wordings of one wish (0.71) from two wishes with the same opening
# ("下次想在家旁边种…", 0.67; "next time I want to … by the lake", 0.77), and a lost wish is worse than
# a repeated one (tests/suites/test_suite_world_time.py, W16).
WISH_ALIKE = 0.85
WISH_ALIKE_CHARS = 8

# The things that a note can name come from the engine (app/world/names.py: each block, item and animal, with
# its words in en, zh, zh-tw and ja). A note that names a checked thing when the record of the visit does not
# have it is not kept.
# Words that hold a word of a thing and are not that thing (a whale is not a fish, to fish is not a fish,
# a panda is not a cat, a frying pan is not bread). They are taken out of a note before the check.
NOT_THINGS = ("钓鱼", "釣魚", "釣り", "鲸鱼", "鯨魚", "鲸", "鯨", "熊猫", "熊貓", "パンダ", "フライパン", "猫头鹰", "貓頭鷹")
# The CJK words, longest first: a long word (鱼竿) is found and taken out before a short one (鱼) is tested.
# The words of a thing that is not checked are taken out too (煤矿 is not 煤), and give no result.
# The things of her room (names.ROOM_THINGS) are checked as the things of her land.
ALL_THINGS = {**WORLD_THINGS, **ROOM_THINGS}
# For a visit to the real game (app/world_body_visit.py).
REAL_THINGS = {**ALL_THINGS, **GAME_THINGS}
# The names of a crafting table have a word of `craft`, and to stand beside one is not to craft.
TABLE_NAMES = ("crafting table", "crafting_table", "合成台")


def _english(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z])" + re.escape(term) + r"(?:s|es)?(?![a-z])")


def _tables(things: dict) -> tuple[list[tuple[str, str]], dict[str, tuple[re.Pattern[str], ...]], frozenset[str]]:
    """The CJK words with their terms, the English words of each term, and the terms that are checked."""
    return (sorted({(word, term) for term, names in things.items() for word in (*names.zh, *names.zh_tw, *names.ja)},
                   key=lambda pair: (-len(pair[0]), pair)),
            {term: tuple(_english(word) for word in names.en) for term, names in things.items()},
            frozenset(term for term, names in things.items() if names.check))


_HER_TABLES, _REAL_TABLES = _tables(ALL_THINGS), _tables(REAL_THINGS)


def _without_names(text: str, names: Any) -> str:
    for name in sorted((str(n) for n in names or () if str(n).strip()), key=len, reverse=True):
        text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    return text


def unseen_things(text: str, record: str, names: Any = (), *, real: bool = False) -> list[str]:
    """The things (engine names, app/world/names.py) that `text` names and `record` does not have.

    `names` are the names that she gave to places and animals: a name is not a thing ("Rabbit Hill").
    With `real`, the visit was to the real game, which writes `coal_ore`.
    """
    text = _without_names(text, names)
    cjk, patterns_of, checked = _REAL_TABLES if real else _HER_TABLES
    if real:
        text, record = text.replace("_", " "), record.replace("_", " ")
    for word in NOT_THINGS:
        text = text.replace(word, " ")
    found = set()
    for word, term in cjk:
        if word in text:
            found.add(term)
            text = text.replace(word, " ")
    low, source = text.casefold(), record.casefold()
    found.update(term for term, patterns in patterns_of.items() if any(p.search(low) for p in patterns))
    # A word can name two kinds (桌子: a table of her land or a desk in her room): the record of either counts.
    return sorted(term for term in found & checked
                  if not any(p.search(source) for kind in (term, *SAME_KIND.get(term, ())) for p in patterns_of[kind]))


# The parts of a note: the verb check reads each part alone, so a negation in one part does not hide a verb
# in another part.
_PARTS = re.compile(r"[，。,.;；:：！!？?、\n「」『』\"“”()（）]|\band\b|\bbut\b|\bthen\b|然后|然後|但是|可是|けど")
_VERB_EN = {kind: re.compile(r"(?<![a-z])(?:" + "|".join(verb.en) + r")(?![a-z])") for kind, verb in VERBS.items()}
_NOT_DONE_EN = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(w) for w in NOT_DONE_EN if w != "n't") + r")(?![a-z])|n't")


def said_done(text: str, names: Any = ()) -> set[str]:
    """The kinds of action (VERBS) that `text` says that she did. A part with a negation, a wish, a try or an
    earlier time (NOT_DONE_WORDS) says nothing. Her names of places and animals are taken out first."""
    kinds: set[str] = set()
    for part in _PARTS.split(_without_names(text, names).casefold()):
        if not part.strip() or any(w in part for w in NOT_DONE_WORDS) or _NOT_DONE_EN.search(part):
            continue
        kinds.update(kind for kind, verb in VERBS.items() if any(w in part for w in verb.cjk) or _VERB_EN[kind].search(part))
    return kinds


def done_kinds(steps: list[Any]) -> set[str]:
    """The kinds of action (VERBS) that the record of a visit has as done (a refusal starts with NOT_DONE)."""
    kinds: set[str] = set()
    for one in steps:
        if one.result.startswith(engine.NOT_DONE):
            continue
        if one.action == "use":
            verb = (one.args.get("do") if isinstance(one.args, dict) else None)
            verb = " ".join(re.sub(r"[_\-]", " ", verb).split()).casefold() if isinstance(verb, str) else ""
            kinds.update({"feed": {"feed"}, "pet": {"pet"}, "name": {"name"}, "put": {"place"}}.get(verb, set()))
        elif one.action == "place":
            kinds.add("plant" if one.result.startswith("You planted") else "place")
        elif one.action in ("plant", "dig", "craft"):
            kinds.add(one.action)
        elif one.action == "name_place":
            kinds.add("name")
    return kinds


def keep_wish(world: engine.World, text: str, now: float) -> tuple[str, list[str]]:
    """Keep `text` as a wish of her world, with the time `now`.

    Each kept wish that is alike (WISH_ALIKE) goes first, so the new wording and its time replace it.
    Returns the wish that was kept ("" for no words) and the wishes that it replaced.
    """
    wish = one_line(text, WISH_CHARS)
    if not wish:
        return "", []
    pairs = list(zip(world.wishes, engine.wish_times(world), strict=True))
    gone = [old for old, _ in pairs if alike(old, wish, ratio=WISH_ALIKE, min_chars=WISH_ALIKE_CHARS)]
    if gone:
        world.wishes = [old for old, _ in pairs if old not in gone]
        world.wished = [when for old, when in pairs if old not in gone]
    return engine.add_wish(world, wish, now), gone


def settle_wishes(world: engine.World, shown: list[str], done: tuple[int, ...], replaces: int,
                  later: str, now: float) -> tuple[str, int]:
    """Her wishes after her note: the wishes `done` leave, and `later` takes the place of wish `replaces`
    (0: it is a new wish; keep_wish still replaces a near copy). The numbers are numbers in `shown`, the
    list that the note prompt showed. Returns the outcome of `later` (kept, replaced or none) and how many
    wishes left as done."""
    finished = {shown[n - 1] for n in done if 1 <= n <= len(shown)} & set(world.wishes)
    replaced = bool(later) and 1 <= replaces <= len(shown)
    gone = finished | ({shown[replaces - 1]} if replaced else set())
    pairs = list(zip(world.wishes, engine.wish_times(world), strict=True))
    left = [(wish, when) for wish, when in pairs if wish not in gone]
    if len(left) != len(pairs):
        world.wishes, world.wished = [w for w, _ in left], [t for _, t in left]
        world.revision += 1
    if not later:
        return "none", len(finished)
    kept, near = keep_wish(world, later, now)
    if not kept:
        return "none", len(finished)
    return ("replaced" if replaced or near else "kept"), len(finished)


@dataclass(frozen=True)
class Note:
    did: str = ""
    felt: str = ""
    tell: str = ""
    # Why the note is not kept ("" when it is kept or when she wrote none).
    reason: str = ""
    # Why the line to tell is not kept ("" when it is kept or when she wrote none).
    tell_reason: str = ""
    # What she feels like doing in her world next time (kept as a wish of the world).
    next: str = ""
    next_reason: str = ""
    # The number of the kept wish that `next` takes the place of (0: `next` is a new wish).
    replaces: int = 0
    # The numbers of the kept wishes that she did or does not want any more (they leave the list).
    done: tuple[int, ...] = ()


def _lines(value: Any) -> list[str]:
    if not isinstance(value, str):
        return []
    return [" ".join(line.split()) for line in value.splitlines() if line.strip()]


def _blocked(claim: str, muted: Any, record: str, names: Any, done: Any, *, felt: str = "", real: bool = False) -> str:
    text = f"{claim} {felt}".strip()
    if is_injection_memory(text):
        return "directive"
    if mentions_muted(text, muted):
        return "muted_name"
    if unseen_things(text, record, names, real=real):
        return "not_seen"
    if done is not None and said_done(claim, (*names, *TABLE_NAMES) if real else names) - set(done):
        return "not_done"
    return ""


def _line_reason(lines: list[str], limit: int) -> str:
    if len(lines) > 1:
        return "lines"
    return "too_long" if len(" ".join(lines)) > limit else ""


def wish_number(value: Any, count: int) -> int:
    """The number of one of `count` kept wishes (1 to count), or 0. Model output (rule 4): only a whole
    number in that range counts; `null`, a bool, a string, a float (also `1e999`) and a list give 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if 1 <= value <= count else 0


def done_numbers(value: Any, count: int) -> tuple[int, ...]:
    """The numbers in `done_wishes`, each one time, low first. A value that is not a list, or a list with
    more values than she keeps wishes, gives none; a bad value in a short list is left out."""
    if not isinstance(value, list) or len(value) > count:
        return ()
    return tuple(sorted({n for n in (wish_number(v, count) for v in value) if n}))


def clean_note(data: Any, record: str, muted: Any = (), names: Any = (), wishes: int = 0,
               done: Any = None, real: bool = False) -> Note:
    """Her note from the model's JSON. Model output is untrusted (rule 4): each value is checked.

    `did` is one or two lines of at most DID_CHARS, `felt` one line of at most FELT_CHARS, `tell`
    one line of at most TELL_CHARS, `next` one line of at most WISH_CHARS. A note with instruction text,
    a muted name, or a thing that the record of the visit does not have is not kept. A bad `tell` or
    `next` drops only that line. `next` is about later, so it has no truth check. `names` are the names
    of her places and animals (not things). `wishes` is how many wishes the note prompt showed:
    `next_replaces` and `done_wishes` are numbers of those wishes, and a bad number is left out.

    `done` lists the completed actions (done_kinds). If `did` or `tell` claims another action, reject that field
    (`not_done`). None: no verb check. `real`: see `unseen_things`.
    """
    if not isinstance(data, dict):
        return Note(reason="unparsed")
    did_lines, felt_lines = _lines(data.get("did")), _lines(data.get("felt"))
    did, felt = " ".join(did_lines), " ".join(felt_lines)
    tell_lines, next_lines = _lines(data.get("tell")), _lines(data.get("next"))
    tell, later = " ".join(tell_lines), " ".join(next_lines)
    next_reason = ""
    if later:
        next_reason = _line_reason(next_lines, WISH_CHARS) or (words_check(muted)(later) and "blocked")
        if next_reason:
            later = ""
    wish_part = {
        "next": later, "next_reason": next_reason, "done": done_numbers(data.get("done_wishes"), wishes),
        "replaces": wish_number(data.get("next_replaces"), wishes) if later else 0,
    }
    if not did:
        return Note(reason="", **wish_part)
    if len(did_lines) > DID_LINES or len(felt_lines) > 1:
        return Note(reason="lines", **wish_part)
    if len(did) > DID_CHARS or len(felt) > FELT_CHARS:
        return Note(reason="too_long", **wish_part)
    reason = _blocked(did, muted, record, names, done, felt=felt, real=real)
    if reason:
        return Note(reason=reason, **wish_part)
    tell_reason = ""
    if tell:
        tell_reason = _line_reason(tell_lines, TELL_CHARS) or (
            "blocked" if thought_text_blocked(tell) else _blocked(tell, muted, record, names, done, real=real)
        )
        if tell_reason:
            tell = ""
    return Note(did=did, felt=felt, tell=tell, tell_reason=tell_reason, **wish_part)


def words_check(muted: Any) -> Callable[[str], str]:
    """The check of her words in the world (signs, names, her goal, her wishes): "" or the reason."""

    def check(text: str) -> str:
        if mentions_muted(text, muted):
            return "a name in these words is one that you do not write."
        if thought_text_blocked(text):
            return "these words cannot be kept here: no private details and no instructions."
        return ""

    return check
