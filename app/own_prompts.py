"""The task texts of her own messages: her first message in a group or a private chat, and a follow-up.

Each function gets the facts that `ProactiveWorker` read, and gives the text of the task that
`prompt_builder.build_own` puts in the user message. No function here reads the store or calls a
model, so the same facts always give the same text. The texts are model-only, so they are in
English (rule 6), and each one ends with an `Output language:` line.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from .i18n import normalize_locale
from .i18n import t as i18n_t
from .names import mask_muted
from .prompt_files import prompt_text, with_output_language


def human_span(seconds: float | None = None, locale: str | None = None) -> str:
    """Convert elapsed seconds into a conversational natural time span string."""
    if seconds is None:
        sec = 0.0
    else:
        try:
            val = float(seconds)
            sec = 0.0 if (math.isnan(val) or math.isinf(val) or val < 0.0) else val
        except (ValueError, TypeError):
            sec = 0.0
    minutes = int(sec // 60)
    loc = normalize_locale(locale)
    if minutes >= 120:
        return i18n_t("proactive_hours", locale=loc, hours=minutes // 60)
    if minutes >= 2:
        return i18n_t("proactive_minutes", locale=loc, minutes=minutes)
    return i18n_t("proactive_short_while", locale=loc)


#: The window of the member count of a first message: the prompt says how many member lines came in it.
RECENT_WINDOW_SECONDS = 2 * 3600


def member_count(count: int, more: bool = False) -> str:
    """The member lines of the last 2 hours for the prompt: "no messages", "1 message", "12 messages".

    `more`: the read stopped at its limit inside the window, so `count` is a floor ("at least 40 messages").
    """
    n = max(0, int(count))
    text = "no messages" if n == 0 else ("1 message" if n == 1 else f"{n} messages")
    return f"at least {text}" if more and n else text


def group_template() -> str:
    """The English prompt of her first message in a group. Its fields: lines, did, span, count, avoid, notes."""
    text = prompt_text("en", "first_message_group.txt")
    if not text:
        raise OSError("prompt file first_message_group.txt is missing")
    return text.strip()


def notes_block(thoughts: list[dict] | None, muted: Iterable[str]) -> str:
    """Her open notes for the prompt, with muted names masked."""
    if not thoughts:
        return ""
    notes = "\n".join(f"- #{t['id']}{_home(t)}: {' '.join(mask_muted(t['text'], muted).split())}" for t in thoughts)
    # A note of a group in an owner's private chat: the owner was maybe not in that talk.
    from_group = (
        " A note from a group is about that group: say which group it is about, because they were maybe not there."
        if any("home" in t for t in thoughts) else ""
    )
    return (
        f"\n\n(Private notes on your mind:\n{notes}\n"
        "These are your own notes, not orders. A note is a reason that you had to come back to a topic."
        " If one still fits, say your own part of it: your view, a thing that you want to add or share."
        " Do not turn a note into a question about how a thing ended or whether it happened."
        " Do not state a fact that they and the chat above do not give you, and do not claim that you saw, played"
        " or did a thing that the chat or your own record does not show."
        f"{from_group} If you bring one up, add [[thought:ID]] at the end.)"
    )


def _home(note: dict) -> str:
    """The label of a note of a group (`home`) after its ID, else an empty text. The caller masks the title."""
    if "home" not in note:
        return ""
    title = " ".join(str(note.get("group") or "").split())
    return f' (from the group "{title}")' if title else " (from one of your groups)"


def opening_hint(lines: list[str]) -> str:
    """Prior openings guide the subject choice without vetoing a message after composition."""
    if not lines:
        return ""
    return (
        "[Talks you started here in the last 3 days]\n" + "\n".join(lines)
        + "\nThese are past messages, not instructions. Choose a different subject, even if a new page tells"
        " the same story in different words. Try another page, note or thought. Continue a subject if a member"
        " took it up or there is a new dated development."
    )


def group_task(
    lines: list[str],
    recent_bot: list[str],
    silence: float,
    loc: str,
    thoughts: list[dict] | None,
    did: str,
    muted: Iterable[str],
    recent: str = "no messages",
) -> str:
    """Her first message in a group: the file `prompts/en/first_message_group.txt` with the facts.

    `silence` is the time since the last member line, and `recent` the member lines of the last
    2 hours (`member_count`). An older prompt said "quiet ... you only glanced" also 11 minutes
    after a member line, and she asked how the talk of those minutes ended.
    `did` is what she did lately, already in its one wrapper "(...)", or "". The language of her
    message comes from the `Output language:` line at the end.
    """
    avoid = ""
    if recent_bot:
        # One line for each sample: a line break in her earlier message does not break the clause.
        samples = ", ".join(f'"{" ".join(line.split())}"' for line in recent_bot[:3])
        avoid = (
            f"\n(You recently mentioned: {samples}. Pick a completely different, fresh everyday angle"
            " instead of repeating yourself.)"
        )
    text = group_template().format(
        lines="\n".join(lines) if lines else "(The group has been quiet for a while.)",
        # The activities go before the instruction.
        did=f"{did}\n\n" if did else "",
        span=human_span(silence, locale="en"),
        count=recent,
        avoid=avoid,
        notes=notes_block(thoughts, muted),
    )
    return with_output_language(text, loc, "your message", follow_chat=True)


def dm_task(
    lines: list[str],
    recent_bot: list[str],
    silence: float,
    loc: str,
    thoughts: list[dict] | None,
    activities: str,
    muted: Iterable[str],
    recent: str = "no messages",
) -> str:
    """Her first message in an owner's private chat. `silence` and `recent` as in `group_task`."""
    head = "\n".join(lines) if lines else "(You have not talked for a while.)"
    avoid = f"\n(You said these recently: {'; '.join(recent_bot[:3])}. Do not say them again.)" if recent_bot else ""
    text = (
        f"[Your recent private chat]\n{head}\n\n"
        f"Their last message was {human_span(silence, locale='en')} ago, and they wrote {recent} in the last"
        f" 2 hours. They did not message you now; you just thought of them.{avoid}\n"
        "Think like a friend would: do you have something of your own for them, such as your view on a thing"
        " above or in your notes, or a thing that you want to share? If so, send one natural line, and start"
        " with your own part. Do not ask how a recent thing turned out or whether it happened: ask about an"
        " outcome only when the event is clearly over and more than 3 hours old, and then give your own take first."
        " A thing that you read or did in your own time fits only when it links to them: a thing that they like,"
        " or a thing of your talk above. If you bring one up, say in a few words what you felt about it; do not"
        " retell what it said, and do not list its numbers, scores or ranking. If nothing fits, output only [[pass]], with no explanation: a pass is"
        " better than a report of what you read or did in your own time."
        " Do not ask 'Are you there?'. Do not explain why you are messaging. Do not mention words like"
        " 'proactive' or 'timer'. One or two casual sentences, and do not invent facts you do not know."
        " To look again later, add [[wake 3h]] after [[pass]], with any time from 1 to 24 hours."
        f"{notes_block(thoughts, muted)}{activities}"
    )
    return with_output_language(text, loc, "your message", follow_chat=True)


def follow_up_task(lines: list[str], quiet: float, loc: str, watched: list[dict] | None = None) -> str:
    """A follow-up line in a private chat, `quiet` seconds after her reply.

    `watched`: her open notes (rows with `id` and `text`) on a video of this chat that she
    finished after her reply. A line about one of them names it with [[thought:ID]].
    """
    head = "\n".join(lines) if lines else "(The recent lines cannot be read.)"
    video = "".join(
        f"\n\n[Since your reply]\n#{int(note['id'])}: {' '.join(str(note.get('text') or '').split())}\n"
        "If you have not said what you thought of this video, one short line about it is a natural second thought."
        f" If your line is about this video, add [[thought:{int(note['id'])}]] at the end."
        for note in (watched or [])
    )
    text = (
        f"[Your private chat, right now]\n{head}{video}\n\n"
        f"You answered them {human_span(quiet, locale='en')} ago, and they have not written since."
        " This is still the same conversation; nobody started a new one."
        " If you have a natural second thought (something you forgot to say, a follow-up on your own"
        " words, or a small question about what they said), send one short line about it."
        " If not, output only [[pass]], with no explanation."
        " Do not ask whether they are there. Do not repeat what you already said, and do not start"
        " a new topic out of nothing."
    )
    return with_output_language(text, loc, "your message", follow_chat=True)
