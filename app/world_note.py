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
from collections.abc import Callable, Collection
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
_CJK = sorted({(word, term) for term, names in ALL_THINGS.items() for word in (*names.zh, *names.zh_tw, *names.ja)},
              key=lambda pair: (-len(pair[0]), pair))


def _english(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z])" + re.escape(term) + r"(?:s|es)?(?![a-z])")


_THING_RES = {term: tuple(_english(word) for word in names.en) for term, names in ALL_THINGS.items()}
_CHECKED = frozenset(term for term, names in ALL_THINGS.items() if names.check)


def _without_names(text: str, names: Any) -> str:
    for name in sorted((str(n) for n in names or () if str(n).strip()), key=len, reverse=True):
        text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    return text


def unseen_things(text: str, record: str, names: Any = ()) -> list[str]:
    """The things (engine names, app/world/names.py) that `text` names and `record` does not have.

    `names` are the names that she gave to places and animals: a name is not a thing ("Rabbit Hill").
    """
    text = _without_names(text, names)
    for word in NOT_THINGS:
        text = text.replace(word, " ")
    found = set()
    for word, term in _CJK:
        if word in text:
            found.add(term)
            text = text.replace(word, " ")
    low, source = text.casefold(), record.casefold()
    found.update(term for term, patterns in _THING_RES.items() if any(p.search(low) for p in patterns))
    # A word can name two kinds (桌子: a table of her land or a desk in her room): the record of either counts.
    return sorted(term for term in found & _CHECKED
                  if not any(p.search(source) for kind in (term, *SAME_KIND.get(term, ())) for p in _THING_RES[kind]))


# A visit to the real game (app/world_body_visit.py). Its evidence is not a text: it is the set of the names of the game
# (`coal_ore`) that the body confirmed. So a thing that a sentence only mentions is no evidence.
# Words that hold a word of a thing and are not that thing, more than in NOT_THINGS.
GAME_NOT_THINGS = (*NOT_THINGS, "狼藉", "狼狈", "狼狽", "狗尾巴", "狗尾草", "蜘蛛网", "蜘蛛網", "猫着腰", "貓著腰", "鸟瞰", "鳥瞰",
                   "牛乳", "ダイヤル", "ねころ", "パンチ", "パンプス", "兎に角", "馬鹿")
# The names of a crafting table have a word of `craft`, and to stand beside one is not to craft.
TABLE_NAMES = ("crafting table", "crafting_table", "合成台", "合成臺", "クラフト台")
# Two together: one alone can be a part of a face ("ヾ(≧▽≦)ノ") or の in a Chinese text.
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc]{2}")
# She can tell that a thing was not there: the words directly before it, and in Japanese those after it.
# "差点没看到" tells that she did see it, and "ないて" is a cry.
_NOT_MET = r"(?:没|沒)(?:有|看到|看见|看見|见到|見到|找到|发现|發現|挖到|遇到|碰到)?"
_NONE_BEFORE = re.compile(r"(?<!差点)(?<!差點)(?<!差一点)(?<!差一點)(?<!差点就)(?<!差點就)(?<!差一点就)(?<!差一點就)" + _NOT_MET
                          + r"(?:什么|什麼|任何|一[个個把块塊座只隻头頭颗顆])?$"
                          r"|(?<![a-z])(?:no|without|(?:did not|didn't|could not|couldn't|have not|haven't) (?:see|seen|find|found|run into))(?: an?| any)? $")
_NONE_AFTER = re.compile(r"(?:が|は|も)?(?:一[つ匹人個頭]も)?(?:い?な(?:い(?!て|た)|かった)|見つから|見当たら)"
                         r"|一[个個把块塊座只隻头頭颗顆](?:都|也)(?:没|沒)(?:有|看到|看见|看見|见到|見到|找到|发现|發現|挖到|遇到|碰到)")
# `iron_block` is iron, but `wheat_seeds` is no wheat, `glass_pane` no glass and `diamond_pickaxe` no diamond.
_FORMS = ("ore", "ingot", "block", "nugget")


def _index(words_of: Callable[[Any], tuple[str, ...]], pattern: Callable[[str], re.Pattern[str]]) -> list[tuple[re.Pattern[str], frozenset[str]]]:
    """Each word with the things that it names. A thing that is not checked is left out of them."""
    found: dict[str, set[str]] = {}
    for term, names in {**ALL_THINGS, **GAME_THINGS}.items():
        for word in words_of(names):
            found.setdefault(word, set()).update({term} if names.check else ())
    return [(pattern(word), frozenset(found[word])) for word in sorted(found)]


_GAME_EN = _index(lambda names: names.en, _english)
_GAME_ZH = _index(lambda names: (*names.zh, *names.zh_tw), lambda word: re.compile(re.escape(word)))
_GAME_JA = _index(lambda names: (*names.zh, *names.zh_tw, *names.ja), lambda word: re.compile(re.escape(word)))


def _named(name: str) -> frozenset[str]:
    """The things that a name of the game confirms: `deepslate_coal_ore` is coal ore, and no coal."""
    words = name.split("_")
    for start in range(len(words)):
        for pattern, things in _GAME_EN:
            if pattern.fullmatch(" ".join(words[start:])):
                return things
    return _named("_".join(words[:-1])) if len(words) > 1 and words[-1] in _FORMS else frozenset()


def unconfirmed_things(text: str, confirmed: Collection[str]) -> list[str]:
    """The things that `text` names and that no name of the game in `confirmed` is."""
    have = frozenset().union(*map(_named, confirmed))
    missing: set[str] = set()
    # A Japanese word can be a part of a Chinese one (牛), so only a text with kana has the Japanese words too.
    tables = (_GAME_JA if _KANA.search(text) else _GAME_ZH, _GAME_EN)
    for part in _PARTS.split(text.casefold().replace("_", " ")):
        for word in GAME_NOT_THINGS:
            part = part.replace(word, " ")
        found = [(*one.span(), things) for table in tables for pattern, things in table for one in pattern.finditer(part)]
        for start, end, things in found:
            # A word inside a longer one is not that thing (煤 in 煤矿). Two words that share a sign both count (钻石块).
            inside = any(low <= start and end <= high and high - low > end - start for low, high, _ in found)
            if inside or not things or things & have or _NONE_BEFORE.search(part[:start]) or _NONE_AFTER.match(part[end:]):
                continue
            missing |= things
    return sorted(missing)


# The parts of a note: the verb check reads each part alone, so a negation in one part does not hide a verb
# in another part.
_PARTS = re.compile(r"[，。,.;；:：！!？?、\n「」『』\"“”()（）]|\band\b|\bbut\b|\bthen\b|然后|然後|但是|可是|けど")
_VERB_EN = {kind: re.compile(r"(?<![a-z])(?:" + "|".join(verb.en) + r")(?![a-z])") for kind, verb in VERBS.items()}
_NOT_DONE_EN = re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(w) for w in NOT_DONE_EN if w != "n't") + r")(?![a-z])|n't")


# More words for `place` in a visit to the real game, where a wall can be there before she comes.
# "砌好的墙" only describes a wall, and 建造物 is a building.
GAME_BUILT = re.compile(r"(?:建造(?!物)|[造砌搭盖蓋建]好)(?!的)")


def said_done(text: str, names: Any = (), built: re.Pattern[str] | None = None) -> set[str]:
    """The kinds of action (VERBS) that `text` says that she did. A part with a negation, a wish, a try or an
    earlier time (NOT_DONE_WORDS) says nothing. Her names of places and animals are taken out first."""
    kinds: set[str] = set()
    for part in _PARTS.split(_without_names(text, names).casefold()):
        if not part.strip() or any(w in part for w in NOT_DONE_WORDS) or _NOT_DONE_EN.search(part):
            continue
        kinds.update(kind for kind, verb in VERBS.items() if any(w in part for w in verb.cjk) or _VERB_EN[kind].search(part))
        kinds.update({"place"} if built and built.search(part) else ())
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


def _blocked(claim: str, muted: Any, record: str, names: Any, done: Any, *, felt: str = "",
             confirmed: Collection[str] | None = None) -> str:
    text = f"{claim} {felt}".strip()
    if is_injection_memory(text):
        return "directive"
    if mentions_muted(text, muted):
        return "muted_name"
    if unseen_things(text, record, names) if confirmed is None else unconfirmed_things(f"{claim}\n{felt}", confirmed):
        return "not_seen"
    if done is not None and said_done(claim, *((names,) if confirmed is None else ((*names, *TABLE_NAMES), GAME_BUILT))) - set(done):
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
               done: Any = None, confirmed: Collection[str] | None = None) -> Note:
    """Her note from the model's JSON. Model output is untrusted (rule 4): each value is checked.

    `did` is one or two lines of at most DID_CHARS, `felt` one line of at most FELT_CHARS, `tell`
    one line of at most TELL_CHARS, `next` one line of at most WISH_CHARS. A note with instruction text,
    a muted name, or a thing that the record of the visit does not have is not kept. A bad `tell` or
    `next` drops only that line. `next` is about later, so it has no truth check. `names` are the names
    of her places and animals (not things). `wishes` is how many wishes the note prompt showed:
    `next_replaces` and `done_wishes` are numbers of those wishes, and a bad number is left out.

    `done` lists the completed actions (done_kinds). If `did` or `tell` claims another action, reject that field
    (`not_done`). None: no verb check. `confirmed` is for a visit to the real game: the names that take the place of `record`.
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
    reason = _blocked(did, muted, record, names, done, felt=felt, confirmed=confirmed)
    if reason:
        return Note(reason=reason, **wish_part)
    tell_reason = ""
    if tell:
        tell_reason = _line_reason(tell_lines, TELL_CHARS) or (
            "blocked" if thought_text_blocked(tell) else _blocked(tell, muted, record, names, done, confirmed=confirmed)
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
