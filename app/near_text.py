"""How alike two short texts are: the rule of the echo guard (handlers/compose.py), of her wishes
in her world (app/world_time.py), of a note on a topic that a member left (app/proactive.py,
`same_topic`), of her notes of one topic (app/notes.py, `topic_words`), and of her first message
that tells her own topic again (app/proactive.py, `repeats_topic`).
Plain code with no import from the bot, so each of them can use it."""

from __future__ import annotations

import difflib
import re

_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)


def letters(text: str) -> str:
    """The text without punctuation, spaces and case."""
    return _STRIP_RE.sub("", text or "").lower()


def alike(first: str, second: str, *, ratio: float, min_chars: int) -> bool:
    """True when the two texts are at least `ratio` alike (difflib.SequenceMatcher on `letters`).

    A text with fewer than `min_chars` letters is never alike: a short text has too few letters to tell.
    """
    one, two = letters(first), letters(second)
    if len(one) < min_chars or len(two) < min_chars:
        return False
    return difflib.SequenceMatcher(None, one, two).ratio() >= ratio


_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")
# Characters that carry no topic: particles, pronouns, the verbs of a frame ("想问问", "到了没有").
# A pair of characters with one of them is not a topic word.
_FRAME_CHARS = frozenset(
    "的了是在有和就都而及与着或一个我你他她它这那吧吗呢啊呀哦哈嗯唔诶唉没过去来到说想问要会把被又还也很太好"
    "得地不么呗嘛们后头知道怎样"
    "のにはがをでともからまでよりへやねよわさぞぜ"
)
# English words with no topic, and the frame words of her notes ("I want to ask", "was waiting for").
_FRAME_WORDS = frozenset({
    "the", "and", "that", "this", "with", "for", "was", "were", "are", "you", "your", "she", "her",
    "his", "him", "they", "them", "what", "when", "then", "than", "have", "has", "had", "from",
    "about", "just", "also", "been", "will", "would", "could", "should", "there", "their", "again",
    "after", "before", "over", "into", "out", "off", "some", "any", "all", "one", "two", "not",
    "but", "can", "its", "very", "really", "still", "yet", "too", "our", "week", "day", "today",
    "time", "want", "ask", "asked", "wondering", "wonder", "waiting", "wait", "know", "how", "went",
    "later", "see", "find", "maybe",
})


def topic_words(text: str) -> set[str]:
    """The topic words of a text: English words of 3 or more letters, and pairs of CJK characters.

    The frame words (`_FRAME_WORDS`, `_FRAME_CHARS`) are left out.
    """
    low = (text or "").lower()
    words = {w for w in _WORD_RE.findall(low) if w not in _FRAME_WORDS}
    for run in _CJK_RUN_RE.findall(low):
        words |= {
            run[i : i + 2] for i in range(len(run) - 1)
            if run[i] not in _FRAME_CHARS and run[i + 1] not in _FRAME_CHARS
        }
    return words


def same_topic(first: str, second: str) -> bool:
    """True when the two texts share one topic word or more (`topic_words`)."""
    return bool(topic_words(first) & topic_words(second))


# A text repeats a topic when the two texts share this many topic words or more, and the shared words
# are at least REPEAT_SHARE of the topic words of the text with fewer of them.
REPEAT_MIN_WORDS = 3
REPEAT_SHARE = 0.5


def repeats_topic(first: str, second: str) -> bool:
    """True when the two texts tell the same thing: REPEAT_MIN_WORDS shared topic words or more, and at
    least REPEAT_SHARE of the topic words of the text with fewer of them.

    One shared word (`same_topic`) is not enough: her lines of one day share words such as 今天 or 出门.
    """
    one, two = topic_words(first), topic_words(second)
    shared = len(one & two)
    return shared >= REPEAT_MIN_WORDS and shared >= REPEAT_SHARE * min(len(one), len(two))
