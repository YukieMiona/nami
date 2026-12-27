"""Message predicates and sender identification helpers extracted from handlers for independent testing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiogram.types import Message, MessageEntity, MessageOriginHiddenUser

from . import names
from .db.messages import forward_kind
from .i18n import t as i18n_t
from .quotes import user_name

if TYPE_CHECKING:
    from .db.forgetme import Forgetme

ANONYMOUS_BOT_ID = names.ANONYMOUS_BOT_ID


def is_anonymous_sender(message: Message) -> bool:
    """True when message is sent by an anonymous admin or channel."""
    if getattr(message, "sender_chat", None) is not None:
        return True
    user = getattr(message, "from_user", None)
    return bool(user is not None and getattr(user, "id", 0) == ANONYMOUS_BOT_ID)


def topic_of(message: Message) -> int:
    """The ID of the forum topic of `message`, or 0. In a group with no topics, an answer has a thread ID too: that is no topic."""
    if not getattr(message, "is_topic_message", False):
        return 0
    return int(getattr(message, "message_thread_id", 0) or 0)


def display_name(message: Message) -> str:
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and getattr(sender_chat, "title", None):
        return str(sender_chat.title)
    user = getattr(message, "from_user", None)
    if user is None:
        return i18n_t("quote_someone")
    return user_name(user)


def actor_id(message: Message) -> int:
    """User id of the speaker; returns 0 for anonymous admins or channels.

    Checking message.from_user.id directly raises AttributeError on such messages;
    0 matches no owner and cleanly falls into the unauthorized branch.
    """
    user = getattr(message, "from_user", None)
    return int(user.id) if user is not None and getattr(user, "id", None) is not None else 0


def page_author(message: Message) -> int:
    """A forward with a known writer keeps that writer for the current turn."""
    origin = getattr(message, "forward_origin", None)
    return int(getattr(getattr(origin, "sender_user", None), "id", 0) or actor_id(message))


def stored_kind(message: Message, kind: str, bot_id: int) -> str:
    """Preserve the origin for later reads. The live turn and sticker cleanup keep the original kind."""
    if kind == "sticker":
        return kind
    if bot_id and page_author(message) == bot_id:
        return "own_forward"
    origin = getattr(message, "forward_origin", None)
    if (origin and not getattr(message, "is_automatic_forward", False)
            and getattr(getattr(origin, "sender_user", None), "id", None) != actor_id(message)):
        return forward_kind(kind, store=True)
    return kind


def is_statement(message: Message) -> bool:
    """A poll or any forward, even of an earlier line of the sender, is no new request. A reply to it can be one."""
    return not getattr(message, "is_automatic_forward", False) and all(
        getattr(message, field, None) is None
        for field in ("poll", "forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date")
    )


# What stays of a message with no content: who sent it, where and when. All other fields can have the content, also a field
# that a later Bot API adds.
_KEPT_WITHOUT_CONTENT = frozenset({
    "message_id", "date", "chat", "from_user", "sender_chat", "message_thread_id", "is_topic_message", "reply_to_message",
})


def _without_content(message: Message) -> Message:
    return message.model_copy(update=dict.fromkeys(type(message).model_fields.keys() - _KEPT_WITHOUT_CONTENT))


def _forgotten_writer(origin: Any, sender: Any, forgetme: Forgetme) -> str:
    """The name that `Forgetme.drop_lines` finds for the writer of a message from another chat, when that writer used
    /forgetme and is not `sender`; else "". `origin` is the `MessageOrigin` of Telegram. Only a hidden user has no ID:
    then the name decides."""
    user_id = int(getattr(getattr(origin, "sender_user", None), "id", 0) or 0)
    if user_id:
        return f"用户{user_id}" if user_id != getattr(sender, "id", 0) and forgetme.opted_out(user_id) else ""
    name = str(getattr(origin, "sender_user_name", None) or "")
    return name if name != user_name(sender) and forgetme.names_member(name) else ""


def without_forgotten_forward(message: Message, forgetme: Forgetme) -> Message:
    """`message`, or a copy with no content when it is a forwarded message of a member who used /forgetme.

    The row of a forward has the user ID of the member who forwarded it, so no later read can find the writer. For this
    reason the words go out here, before the message is read. The copy is still a forward, from nobody: a check that refuses
    each forward (`batching.own_lines`) refuses it too."""
    if not _forgotten_writer(getattr(message, "forward_origin", None), getattr(message, "from_user", None), forgetme):
        return message
    nobody = MessageOriginHiddenUser(date=message.date, sender_user_name="")
    return _without_content(message).model_copy(update={"forward_origin": nobody})


def without_forgotten_pin(message: Message, forgetme: Forgetme) -> Message:
    """`message`, or a copy whose `pinned_message` has no content when a member who used /forgetme wrote it and a different
    member pins it. The line of a pin has the start of the pinned text, in the row of the member who pins."""
    pinned = getattr(message, "pinned_message", None)
    shown = without_forgotten_forward(pinned, forgetme)
    writer = actor_id(pinned)
    if shown is pinned and writer and writer != actor_id(message) and forgetme.opted_out(writer):
        shown = _without_content(pinned)
    return message if shown is pinned else message.model_copy(update={"pinned_message": shown})


def without_forgotten_answered(message: Message, forgetme: Forgetme) -> tuple[Message, str | None]:
    """`message` with no words of a member who used /forgetme in what it answers: a forwarded message of this chat, the
    notice of a pin, or a message of another chat (`external_reply`). An answer to a message of the member in this chat stays as it is:
    `Forgetme.drop_lines` finds it by the user ID.

    The second value is None when nothing changed. Else it is the name for `reply_to_name` of an answer to another chat,
    so that `Forgetme.drop_lines` finds that row too, or "" for an answer to a forward or to a pin. The recent chat shows
    the name of a hidden user, as it does for an answer in this chat; it shows no ID (`names.name_to_show`)."""
    # First: in a forum topic, Telegram also gives the first message of the topic as `reply_to_message`.
    external = getattr(message, "external_reply", None)
    writer = _forgotten_writer(getattr(external, "origin", None), getattr(message, "from_user", None), forgetme)
    if writer:
        blank = external.model_copy(update=dict.fromkeys(type(external).model_fields))
        return message.model_copy(update={"external_reply": blank, "quote": None, "reply_to_message": None}), writer
    answered = getattr(message, "reply_to_message", None)
    shown = without_forgotten_forward(answered, forgetme)
    if getattr(shown, "pinned_message", None) is not None:
        shown = without_forgotten_pin(shown, forgetme)
    if shown is answered:
        return message, None
    return message.model_copy(update={"reply_to_message": shown, "quote": None}), ""


def group_event(message: Message) -> str:
    """Which kind of service message this is, or '' for a normal one.

    Telegram ships joins, leaves, title changes and pins inside the ``message``
    update, so they were always arriving — `describe_attachment` had no label
    for them, which made the media branch drop them before they were stored.
    """
    if getattr(message, "new_chat_members", None):
        return "join"
    if getattr(message, "left_chat_member", None) is not None:
        return "leave"
    if (getattr(message, "new_chat_title", "") or "").strip():
        return "title"
    if getattr(message, "pinned_message", None) is not None:
        return "pin"
    return ""


def is_channel_pin(pinned: Message) -> bool:
    """Check whether the pinned message is an automatic forward from a channel to a discussion group.

    Channel posts automatically forwarded to discussion groups are flagged with is_automatic_forward=True.
    Note: this flag is associated with the message itself, so historical posts also carry it.
    It indicates whether the message is a channel copy, not whether the pin event itself was automatic.
    """
    return bool(getattr(pinned, "is_automatic_forward", False))


AUTO_PIN_MAX_AGE_SECONDS = 300.0
"""Time window in seconds after post creation during which pinning is considered an automatic new post pin.

When channel posts enter discussion groups, Telegram pins them within seconds; manual admin pins
of older messages occur long after this window.
"""

TELEGRAM_SERVICE_USER_IDS = names.TELEGRAM_SERVICE_USER_IDS
"""Telegram official system service and channel bot IDs.

- 777000: Telegram Service Notifications / default system identity when auto-forwarding channel posts.
- 136817688: Channel_Bot, managed bot ID when operating anonymously on behalf of a channel.
"""


def chat_type_of(obj: object) -> str:
    """String representation of Chat.type."""
    ctype = getattr(obj, "type", "")
    return str(getattr(ctype, "value", ctype) or "")


def _pin_age_seconds(service: Message, pinned: Message) -> float:
    """Seconds elapsed between post creation and current pin event.

    Returns 0 when timestamps are unavailable (legacy data or test mocks) to preserve existing behavior.
    """
    newer = getattr(service, "date", None)
    older = getattr(pinned, "date", None)
    if newer is None or older is None:
        return 0.0
    try:
        return max(0.0, (newer - older).total_seconds())
    except (TypeError, AttributeError):
        return 0.0


def is_auto_channel_pin(
    service: Message, pinned: Message, window: float = AUTO_PIN_MAX_AGE_SECONDS
) -> bool:
    """Check whether this pin event was automatically triggered by Telegram upon channel post publishing.

    Only automatic channel pins should be auto-unpinned. Requires three conditions:
    1. The pinned message is an automatic forward of a channel post (is_automatic_forward).
    2. The actor initiating the pin is not a human operator: service message from_user is empty
       or matches official Telegram system/channel bot accounts (777000, 136817688).
    3. The pinned message is newly published: created within ``window`` seconds of the pin event.
    """
    if not is_channel_pin(pinned):
        return False
    from_user = getattr(service, "from_user", None)
    if from_user is not None and getattr(from_user, "id", 0) not in TELEGRAM_SERVICE_USER_IDS:
        return False
    sender = getattr(service, "sender_chat", None)
    if sender is not None and chat_type_of(sender) != "channel":
        return False
    return _pin_age_seconds(service, pinned) <= window


def _extract_entity_text(entity: MessageEntity | object, text: str) -> str:
    """Extract entity text respecting Telegram's UTF-16 code unit offset and length standard."""
    if not text:
        return ""
    if hasattr(entity, "extract_from") and callable(entity.extract_from):
        try:
            return entity.extract_from(text)
        except Exception:
            pass
    try:
        encoded = text.encode("utf-16-le")
        start = getattr(entity, "offset", 0) * 2
        end = (getattr(entity, "offset", 0) + getattr(entity, "length", 0)) * 2
        return encoded[start:end].decode("utf-16-le", errors="ignore")
    except Exception:
        off = getattr(entity, "offset", 0)
        ln = getattr(entity, "length", 0)
        return text[off : off + ln]


def is_at_bot(message: Message, username: str, names: tuple[str, ...] = ()) -> bool:
    """True when the line reaches the bot through a Telegram entity.

    Either the text spells out its @handle, or the client attached a mention /
    text_mention entity whose covered text carries the handle or a known name.
    """
    body = message.text or message.caption or ""
    if not body:
        return False
    lowered = body.lower()
    handle = (username or "").lstrip("@").lower()
    if handle and f"@{handle}" in lowered:
        return True

    entities = list(message.entities or []) + list(message.caption_entities or [])
    for entity in entities:
        if entity.type not in ("mention", "text_mention"):
            continue
        fragment = _extract_entity_text(entity, body).lower()
        if handle and handle in fragment:
            return True
        if any(len(n) >= 2 and n.lower() in fragment for n in names):
            return True
    return False


def is_named_bot(
    message: Message,
    names: tuple[str, ...],
    text_override: str | None = None,
) -> bool:
    """True when the bot is called by name without an @.

    Chinese has no word boundaries, so a trailing-character guard would reject
    the most common phrasing (「叫小鲸出来」). Plain containment is what the
    group actually types; the length floor is what keeps a one-character name
    from matching everything.
    """
    body = text_override if text_override is not None else (message.text or message.caption or "")
    if not body:
        return False
    lowered = body.lower()
    return any(len(name) >= 2 and name.lower() in lowered for name in names)


# Separators that may follow her name in a bare call.
_CALL_SEPARATORS = " \u3000,，。.!！?？~～:：;；、"


def is_bare_call(
    message: Message,
    names: tuple[str, ...],
    text_override: str | None = None,
) -> bool:
    """True when the whole line is just a name for her.

    Only her own names count. A generic word such as "bot" is not a call: members
    use it to talk about bots, and she answered those lines by mistake.
    """
    body = (text_override if text_override is not None else (message.text or message.caption or "")).strip()
    if not body:
        return False
    stripped = body.strip(_CALL_SEPARATORS)
    if not stripped:
        return False
    lowered = stripped.lower()
    for word in (name.lower() for name in names):
        if lowered == word:
            return True
        tail = lowered[len(word) : len(word) + 1]
        if lowered.startswith(word) and tail in _CALL_SEPARATORS:
            return True
    return False


def addressed_other_bot(message: Message, username: str, bot_id: int) -> bool:
    """True when the line is aimed at a different bot.

    MaiBot calls this OTHER_ASSISTANT_ADDRESSEE_PATTERN, and the point is to
    keep out of a conversation between somebody and another bot. Telegram bot
    usernames end in "bot" by convention, so an @-mention that ends that way
    and is not ours counts; a text_mention carries the user object directly.
    """
    body = message.text or message.caption or ""
    entities = list(message.entities or []) + list(message.caption_entities or [])
    if not body or not entities:
        return False
    mine = (username or "").lstrip("@").lower()
    for entity in entities:
        if entity.type == "mention":
            fragment = (
                _extract_entity_text(entity, body).lstrip("@").lower()
            )
            if fragment and fragment != mine and fragment.endswith("bot"):
                return True
        elif entity.type == "text_mention":
            user = getattr(entity, "user", None)
            if user is None or int(getattr(user, "id", 0) or 0) == int(bot_id):
                continue
            if getattr(user, "is_bot", False):
                return True
    return False


def is_reply_to_bot(message: Message, bot_id: int) -> bool:
    origin = message.reply_to_message
    return bool(origin and origin.from_user and origin.from_user.id == bot_id)
