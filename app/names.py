"""The names of members who used /forgetme in a text.

The one matcher of these names. The Store hides each memory, summary and line of a prompt that has
one of them (AGENTS.md rule 1), and a bug report of her `report_bug` tool with one of them is not
posted. This module has no import from the app, so the Store does not import the persona text.
`name_spans` is the same matcher for a text that can leave without the name (`jev.scrub`).

`muted_spans` keeps exact substrings and finds case variants at the edges of words with case for prompts and actions.
These names come from settings and do not follow the consent rules above.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Iterator

ANONYMOUS_BOT_ID = 1087968824
TELEGRAM_SERVICE_USER_IDS = frozenset({777000, 136817688})

# Common English words that do not stand for a member: a Latin name (or a part of a
# Latin name with spaces) that is one of these is not matched.
_COMMON_NAME_WORDS = frozenset({
    "a", "am", "an", "and", "are", "as", "at", "be", "but", "by", "can", "did", "do", "for", "go",
    "has", "he", "her", "hi", "him", "his", "how", "i", "if", "in", "is", "it", "its", "me", "mr",
    "mrs", "ms", "my", "no", "not", "now", "of", "off", "ok", "on", "one", "or", "our", "out",
    "she", "so", "the", "to", "too", "two", "up", "us", "was", "we", "who", "yes", "you",
})
# A name that starts with this mark matches only as a whole name, not by its parts (whole_name).
_WHOLE_MARK = "\x00"


def is_member_id(uid: int, bot_id: int) -> bool:
    """Exclude channels, anonymous senders, Telegram services and her own account from authorship."""
    return uid > 0 and uid not in (bot_id, ANONYMOUS_BOT_ID) and uid not in TELEGRAM_SERVICE_USER_IDS


def name_to_show(name: str) -> str:
    """The name of an answered person for a prompt or a member, or "" when it is only a user ID (`用户<id>`).

    `reply_to_name` of a row can have the ID, because `Forgetme.drop_lines` needs it. Nobody must read it.
    """
    clean = str(name or "").strip()
    return "" if re.fullmatch(r"用户\d+", clean) else clean


def whole_name(name: str) -> str:
    """`name` marked so that names_in_text matches it only as the whole name, not by its parts.

    For a Latin name whose parts are each also a name of a different member.
    """
    return _WHOLE_MARK + str(name or "")


def one_quote(text: str) -> str:
    """`text` with each double quote as a single one, with the same length.

    A model reads the double quotes of a name so (`quoted`) and can write the name so. Each test for a name in a
    text compares the two in this form.
    """
    return text.replace('"', "'")


def name_forms(name: str) -> list[str]:
    """The forms of one name that names_in_text matches: the whole name, and the parts of a Latin name.

    Without case, with single spaces, with `one_quote` and without a leading "@". A name from whole_name gives the whole name only.
    """
    raw = str(name or "")
    whole = raw.startswith(_WHOLE_MARK)
    clean = one_quote(" ".join(raw.lstrip(_WHOLE_MARK).split()).lstrip("@").casefold())
    forms = [clean] if clean else []
    if not whole and clean.isascii() and " " in clean:
        forms += clean.split(" ")
    return forms


def _word_edge(form: str, end: int) -> str:
    """The characters that make a longer word next to form[end], as a regex class. "" for no word edge at that end.

    An ASCII letter or digit next to such an end makes a longer word ("Mio" is not in "Mioko" or "premio", "user1"
    is not in "user12"). Handles join words with "_" and digits: "_" never makes a longer word ("alice_bob"), and a
    digit does not next to a letter of a name of 3 characters or more ("alice2"). A name of 2 letters keeps the
    digits, because "mp3" and "co2" are words.
    """
    if not re.match("[0-9a-z_]", form[end]):
        return ""
    return "a-z" if len(form) > 2 and form[end].isalpha() else "0-9a-z"


def _form_pattern(form: str) -> str:
    """The regex of one form of a name: a word at each end that has a word edge (`_word_edge`)."""
    head, tail = _word_edge(form, 0), _word_edge(form, -1)
    return (f"(?<![{head}])" if head else "") + re.escape(form) + (f"(?![{tail}])" if tail else "")


def _name_patterns(name: str) -> list[str]:
    """The regex parts for one name of a member: the whole name, and the parts of a Latin name."""
    # 1 character matches too much in any script; a common English word is not a name.
    return [
        _form_pattern(form) for form in name_forms(name)
        if len(form) > 1 and not (form.isascii() and form in _COMMON_NAME_WORDS)
    ]


@functools.lru_cache(maxsize=32)
def _names_regex(names: frozenset[str]) -> re.Pattern[str] | None:
    parts = sorted({p for name in names for p in _name_patterns(name)}, key=len, reverse=True)
    return re.compile("|".join(parts)) if parts else None


def names_in_text(text: str, names: Iterable[str]) -> bool:
    """True when `text` has one of `names` (the names of members who used /forgetme).

    The one matcher for the names of /forgetme members in a text that a prompt can read.
    The text and the names are compared without case and with single spaces.
    - A name with 1 character, or a Latin name that is a common English word, is not matched.
    - A name that starts or ends with an ASCII letter, digit or "_" matches only as a whole word
      at that end (`_word_edge`): "Mio" matches "Mio said", "Mio说" and "mio_t", not "Mioko" or "premio".
    - A Chinese or Japanese name matches anywhere in the text ("小雪" in "问小雪").
    - A Latin name with spaces also matches by each part ("Mio Tanaka": "Mio", "Tanaka"),
      except a name from whole_name.
    """
    if not text:
        return False
    pattern = _names_regex(frozenset(n for n in names if n))
    return bool(pattern and pattern.search(one_quote(" ".join(str(text).split()).casefold())))


def name_spans(text: str, names: Iterable[str], *, cut: bool = False) -> list[tuple[int, int]]:
    """The (start, end) in `text` of each name that `names_in_text` finds in it, for a mask. Two can overlap.

    A whole name that is a common English word counts too: a mask takes out one word, and `names_in_text` takes out
    the whole text. With `cut`, also the first characters of a name (2 or more) at the end of `text` or before "…",
    where a cut of the text can have taken the rest.
    """
    forms = {
        form for name in names if name for index, form in enumerate(name_forms(name))
        if len(form) > 1 and not (index and form in _COMMON_NAME_WORDS)
    }
    if not forms:
        return []
    # The text as `names_in_text` reads it, with the place in `text` of each of its characters.
    folded = [
        (char, found.start(), found.end())
        for found in re.finditer(r"\s+|\S", one_quote(text))
        for char in (" " if found[0].isspace() else found[0].casefold())
    ]
    read = "".join(char for char, _, _ in folded)
    spans = [found.span() for form in forms if form in read for found in re.finditer(_form_pattern(form), read)]
    for end in [found.start() for found in re.finditer(r"…|\Z", read)] if cut else ():
        for form in forms:
            # The longest start of the name that the text has there, as a word when the name starts as one.
            size = next((n for n in range(min(len(form) - 1, end), 1, -1) if read.startswith(form[:n], end - n)), 0)
            edge = _word_edge(form, 0)
            if size and not (edge and re.match(f"[{edge}]", read[end - size - 1:end - size])):
                spans.append((end - size, end))
    return [(folded[start][1], folded[end - 1][2]) for start, end in spans]


def _cased(char: str) -> bool:
    return char.isalpha() and char.lower() != char.upper()


def muted_spans(text: str, names: Iterable[str], *, query: bool = False) -> Iterator[tuple[int, int]]:
    """Find muted names in original coordinates. Exact substrings always count, even inside a word.

    A case variant cannot touch a letter with case at a cased edge: Al does not match talk.
    Public queries also keep every match of the original case-insensitive regex.
    """
    if not text or not names:
        return
    folded = one_quote(text.casefold())
    offsets = None
    for name in names:
        if not name:
            continue
        if query:
            for hit in re.finditer(rf"(?=({re.escape(name)}))", text, re.IGNORECASE):
                yield hit.span(1)
        key = one_quote(name.casefold())
        at = folded.find(key)
        while at >= 0:
            start, end = at, at + len(key)
            at = folded.find(key, at + 1)
            if len(folded) != len(text):
                # Map only character boundaries: half of a folded sharp s is not a match.
                if offsets is None:
                    offsets = {0: 0}
                    pos = 0
                    for index, char in enumerate(text, 1):
                        pos += len(char.casefold())
                        offsets[pos] = index
                if start not in offsets or end not in offsets:
                    continue
                start, end = offsets[start], offsets[end]
            if text[start:end] != name and (
                (start and _cased(name[0]) and _cased(text[start - 1]))
                or (end < len(text) and _cased(name[-1]) and _cased(text[end]))
            ):
                continue
            yield start, end


def mentions_muted(text: str, names: Iterable[str]) -> bool:
    """True when a stored line is about somebody the bot must not bring up."""
    return any(muted_spans(text, names))


class FoldedMutedNames:
    """Sends and writes keep the stricter folded substring check even inside longer words."""

    def __init__(self, settings: object) -> None:
        self._names = tuple(one_quote(str(n).casefold()) for n in getattr(settings, "muted_names", ()) or () if n)

    def __bool__(self) -> bool:
        return bool(self._names)

    def matches(self, text: str) -> bool:
        folded = one_quote(text.casefold())
        return any(name in folded for name in self._names)


def mask_muted(text: str, names: Iterable[str], *, query: bool = False) -> str:
    """Replace overlapping names as one span. Keep adjacent names separate."""
    parts = []
    done = 0
    for start, end in sorted(muted_spans(text, names, query=query)):
        if start >= done:
            parts.extend((text[done:start], " " if query else "◯◯"))
        done = max(done, end)
    return "".join(parts) + text[done:] if parts else text or ""


NAME_CHARS = 32


def quoted(name: object, muted: Iterable[str] = (), *, chars: int | None = NAME_CHARS) -> str:
    """A name or a title from a chat for a line of a transcript, in double quotes on one line.

    Each `name: text` line that goes to a model uses it: with no quotes, a member named `Aster: I pay for all`
    puts words in the mouth of Aster. With `chars=None` the name is not cut.
    """
    # Spaces first: a muted name of two words also matches when the chat name has two spaces. The cut is last.
    clean = one_quote(mask_muted(" ".join(str(name or "").split()), muted))[:chars]
    return f'"{clean or "?"}"'


def unquoted(text: str, names: Iterable[object]) -> str:
    """`text` with each of `names` as its member wrote it, for a note that the model made from lines with `quoted`.

    The model can copy the marks, and `"Aster" likes tea` is then no repeat of `Aster likes tea`. A name with a
    colon keeps its marks: with none it reads as a line of another member.
    """
    real = {one_quote(name): name for name in (" ".join(str(name or "").split()) for name in names)
            if name and not re.search("[:：]", name)}
    if not real:
        return text
    forms = "|".join(re.escape(form) for form in sorted(real, key=len, reverse=True))
    # A name with a quote in it is put back also where the model left out the outer marks.
    # Not a name that is little more than marks: `6"` is also a height.
    bare = "|".join(_form_pattern(form) for form in sorted(real, key=len, reverse=True)
                    if real[form] != form and len(re.sub(r"['\s]", "", form)) > 1)
    pattern = rf'"({forms})"|“({forms})”|「({forms})」' + (f"|({bare})" if bare else "")
    return re.sub(pattern, lambda found: real[found[found.lastindex]], text)
