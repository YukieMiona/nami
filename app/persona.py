"""The persona prompt: the single most important ingredient in the effect."""

from __future__ import annotations

import contextlib
import random
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from .i18n import normalize_locale
from .i18n import t as i18n_t
from .local_time import Zone, zone_of
from .names import name_to_show
from .persona_text import DEFAULT_REACT_LIST, DEFAULT_TONE, core_persona
from .reply_parse import QUIET_MINUTES_MAX, QUIET_MINUTES_MIN
from .system_prompt import SystemPrompt, join_system_prompt

# Common model emoji outputs mapped to closest available group reaction emojis.
# Emojis already enabled in the group should remain unmapped to avoid blocking native reactions.
_REACT_ALIAS: dict[str, str] = {
    "😂": "🤣",
    "😆": "🤣",
    "😁": "🤣",
    "😄": "🤣",
    "😹": "🤣",
    "🔥": "❤‍🔥",
    "💖": "❤",
    "💕": "❤",
    "💗": "❤",
    "💘": "❤",
    "🥺": "😭",
    "😿": "😭",
    "😞": "😭",
    "😔": "😭",
    "😩": "😭",
    "😫": "😭",
    "😮": "😨",
    "😲": "😨",
    "😳": "😨",
    "😰": "😱",
    "😖": "😨",
    "🙄": "🗿",
    "😑": "🗿",
    "😒": "🗿",
    "🧐": "🤨",
    "😠": "😡",
    "😤": "😡",
    "💢": "😡",
    "👿": "😡",
    "👏": "🎉",
    "🥳": "🎉",
    "✨": "🎉",
    "💯": "🎉",
    "🙌": "🙏",
    "👐": "🙏",
    "👍🏻": "👍",
    "👍🏼": "👍",
    "👍🏽": "👍",
    "👍🏾": "👍",
    "👍🏿": "👍",
    "🤡": "🤣",
}


def _bare_emoji(text: str) -> str:
    """Drop the variation selector so ❤ and ❤️ compare equal."""
    return (text or "").replace("\ufe0f", "").strip()


# Strip variation selectors before dictionary lookup for consistent character matching.
_REACT_ALIAS_BARE: dict[str, str] = {_bare_emoji(k): v for k, v in _REACT_ALIAS.items()}


def normalize_reaction(emoji: str, allowed: Iterable[str] = ()) -> str:
    """Map one model-chosen emoji onto whatever the group actually allows."""
    key = _bare_emoji(emoji)
    if not key:
        return ""
    pool = {_bare_emoji(item) for item in allowed if item}
    if not pool:
        return key
    if key in pool:
        return key
    mapped = _REACT_ALIAS_BARE.get(key, "")
    return mapped if mapped in pool else ""


# ---- ACK reaction selection upon direct invocation -----------------------------
# Select ACK reactions considering message preferences and user deduplication without framework coupling.

ACK_BUCKET_EMOJI: dict[str, str] = {
    "image": "👀",
    "question": "🤔",
    "ask": "👍",
}

_ACK_QUESTION_RE = re.compile(
    r"[?？]"
    r"|(?:吗|呢|嘛|么)\s*$"
    r"|(?:怎么|如何|为什么|为啥|什么|哪里|哪儿|哪个|谁|是不是|有没有|多少)"
    r"|\b(?:how\s+to|how\s+do|why\s+is|what\s+is|where\s+is)\b"
    r"|(?:なんで|どうして|なぜ|なにこれ|どれ|どこ)",
    re.IGNORECASE,
)
_ACK_ASK_RE = re.compile(
    r"(?:帮我|帮忙|求助|请教|求|麻烦|能不能|可不可以|可以吗|行不行|救命|教我|带带)"
    r"|\b(?:please\s+help|help\s+me|teach\s+me|can\s+you\s+help)\b"
    r"|(?:助けて|教えて|お願い|手伝って)",
    re.IGNORECASE,
)


def ack_bucket(media_kind: str = "", text: str = "") -> str:
    """把一条消息归到 ACK 档位：image / question / ask / other。"""
    kind = (media_kind or "").strip().lower()
    if kind and kind != "text":
        return "image"
    body = (text or "").strip()
    if not body:
        return "other"
    if _ACK_QUESTION_RE.search(body):
        return "question"
    if _ACK_ASK_RE.search(body):
        return "ask"
    return "other"


def ack_recent(entries: Iterable[tuple[float, str]], now: float, window: float) -> tuple[str, ...]:
    """同一个人 window 秒内已经点过的表情。window<=0 表示不做同人去重。"""
    if window <= 0:
        return ()
    return tuple(e for ts, e in entries if e and now - ts < window)


def ack_remember(
    entries: Iterable[tuple[float, str]],
    now: float,
    emoji: str,
    window: float,
    cap: int = 8,
) -> list[tuple[float, str]]:
    """记下这次点的表情，顺手丢掉过期的，只留最近 cap 条。"""
    kept = [(ts, e) for ts, e in entries if e and (window <= 0 or now - ts < window)]
    if emoji:
        kept.append((now, emoji))
    return kept[-max(1, cap) :]


def pick_ack_reaction(
    pool: Iterable[str],
    *,
    allowed: Iterable[str] = (),
    bucket: str = "other",
    last: str = "",
    recent: Iterable[str] = (),
    exclude_last: bool = True,
    type_priority: bool = True,
    rng: Callable[[], float] | None = None,
) -> str:
    """按规则挑选 ACK 表情；候选全过滤时回退原池，池空或全不合法时返回空串。"""
    cands: list[str] = []
    for raw in pool:
        folded = normalize_reaction(raw, allowed)
        if folded and folded not in cands:
            cands.append(folded)
    if not cands:
        return ""
    ban: set[str] = set()
    if exclude_last and last:
        ban.add(_bare_emoji(last))
    if recent:
        ban.update(_bare_emoji(e) for e in recent if e)
    usable = [e for e in cands if e not in ban] or cands
    if type_priority:
        wanted = ACK_BUCKET_EMOJI.get((bucket or "").strip().lower(), "")
        folded = normalize_reaction(wanted, allowed) if wanted else ""
        if folded and folded not in ban:
            return folded
    roll = rng() if rng is not None else random.random()
    roll = 0.0 if roll < 0.0 else (0.999999 if roll >= 1.0 else roll)
    return usable[int(roll * len(usable))]


# ---- Reaction feedback scoring for stickers -----------------------------------
# Convert member reactions into score increments (+1, -1, 0) for sticker popularity evaluation.

NEGATIVE_REACTIONS: frozenset[str] = frozenset({"👎", "💩", "🤮", "🤢", "😡", "🤬", "🖕"})


def reaction_weight(emoji: str) -> int:
    """One reaction's score delta for the sticker it was left on."""
    key = _bare_emoji(emoji)
    if not key:
        return 0
    return -1 if key in NEGATIVE_REACTIONS else 1


def reaction_repeat(records: Iterable[dict], user_id: int, old: str, new: str) -> bool:
    """判定是否与最新表态完全一致，用于拦截 Telegram 重复投递的 Reaction 事件。"""
    last: tuple[str, str] | None = None
    for rec in records or ():
        try:
            uid = int(rec["user_id"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if uid == int(user_id or 0):
            last = (str(rec["old_emoji"] or ""), str(rec["new_emoji"] or ""))
    return last == (str(old or ""), str(new or ""))


# How a hostile message is tagged (2 of 5 hostile test lines got
# no tag). Model-only rule, so English for every locale (AGENTS.md rule 6);
# joking name-calling stays tease, so friendly banter costs no affinity.
FELT_RULE_EN = (
    "[[felt]] tag: a hostile insult or dismissal aimed at you is rude, even in one or two words "
    "(for example 滚, 闭嘴, 谁问你了, 你真没用, \"shut up\", \"nobody asked\"). "
    "Joking name-calling in a playful tone (笨蛋 between friends) is tease, not rude. "
    "If it is hard to tell, read the tone: hostility means rude."
)

# Model-only fact (AGENTS.md rule 6): she can choose it; nothing forces it.
QUIET_RULE_EN = (
    "If the member of the latest message aimed at you was rude to you or hurt you, you can choose not to "
    f"answer that member for a time: add [[quiet:MINUTES]] ({QUIET_MINUTES_MIN} to {QUIET_MINUTES_MAX}) to your answer. "
    "It is your choice, not a rule. It ends when the time ends or when you answer that member yourself."
)


# ------------------------------------------------------------------- build helper


def _time_bucket(now: datetime) -> str:
    """向下对齐时间戳至固定分钟窗口，保持场景行在窗口内字节稳定以复用提示词缓存。"""
    return f"{now:%Y-%m-%d %H}:{now.minute // 5 * 5:02d}"


_COUNT_BUCKET_LIMITS = (0, 3, 10, 100, 300)
_AFFINITY_TIER_LIMITS = (30, 55, 75, 90)


def _count_bucket_localized(n: int, locale: str | None = None) -> str:
    """Map a raw message count onto a stable band, so member impressions stop jittering."""
    loc = normalize_locale(locale)
    try:
        count = int(n)
    except (TypeError, ValueError):
        count = 0
    band = next((i for i, limit in enumerate(_COUNT_BUCKET_LIMITS) if count <= limit), len(_COUNT_BUCKET_LIMITS))
    return i18n_t(f"persona_count_bucket_{band}", locale=loc)


def count_bucket(n: int) -> str:
    """Default-locale (zh) count band; kept for callers that predate locales."""
    return _count_bucket_localized(n, locale="zh")


def affinity_tier(affinity: int, msg_count: int = 0, locale: str | None = None) -> tuple[str, str]:
    """Map affinity (0-100) and message count to a relationship tier label and an ASCII bar."""
    score = max(0, min(100, int(affinity if affinity is not None else 50)))
    filled = round(score / 10)
    bar = "■" * filled + "□" * (10 - filled)
    loc = normalize_locale(locale)
    if msg_count <= 3 and score == 50:
        return i18n_t("persona_affinity_new", locale=loc), bar
    tier = next((i for i, limit in enumerate(_AFFINITY_TIER_LIMITS) if score < limit), len(_AFFINITY_TIER_LIMITS))
    return i18n_t(f"persona_affinity_{tier}", locale=loc), bar


_WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAYS_JA = ("月", "火", "水", "木", "金", "土", "日")
_WEEKDAYS_ZH = tuple("一二三四五六日")
_WEEKDAYS_BY_LOCALE = {"en": _WEEKDAYS_EN, "ja": _WEEKDAYS_JA, "zh": _WEEKDAYS_ZH, "zh-tw": _WEEKDAYS_ZH}
_CN_MEASURE_WORDS = "个件只本张台条份支把盒瓶位人斤两岁天顶包套箱束朵打串桶枚卷"
_BIRTHDAY_RE = re.compile(
    rf"(?:((?<!\d)(?:\d{{4}}[-/年]\d{{1,2}}[-/月]\d{{1,2}}[日号]?|\d{{1,2}}月\d{{1,2}}[日号]?|\d{{1,2}}[-/]\d{{1,2}}(?!\d)[日号]?(?!\s*[{_CN_MEASURE_WORDS}]))).{{0,8}}(?:过生日|生日|生诞|周年|纪念日)"
    rf"|(?:过生日|生日|生诞|周年|纪念日)\s*(?:是|在|为|：|:)?\s*((?<!\d)(?:\d{{4}}[-/年]\d{{1,2}}[-/月]\d{{1,2}}[日号]?|\d{{1,2}}月\d{{1,2}}[日号]?|\d{{1,2}}[-/]\d{{1,2}}(?!\d)[日号]?(?!\s*[{_CN_MEASURE_WORDS}]))))",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(r"(?:(?:\d{4}[-/年])?(\d{1,2})[-/月](\d{1,2}))")


_MONTH_NAME_MAP = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_EN_NUM_DATE_RE = re.compile(
    r"(?:(?:birthday|bday|anniversary|born|celebration)\s*[:：]?\s*(?:\b(?:is|on|was|at|of|my|our|his|her|their|the|a)\b\s*)*(?:\d{4}[-/])?(\d{1,2})[-/](\d{1,2})(?!\s*(?:days|weeks|months|years|hours|books|gifts|cards|people|items|friends))\b"
    r"|\b(?:\d{4}[-/])?(\d{1,2})/(\d{1,2})\s*[:：]?\s*(?:\b(?:is|on|was|at|of|my|our|his|her|their|the|a)\b\s*)*(?:birthday|bday|anniversary)\b(?!\s*(?:cakes|gifts|cards|items|decorations|presents|parties|candles))"
    r"|\b\d{4}-(\d{1,2})-(\d{1,2})\s*[:：]?\s*(?:\b(?:is|on|was|at|of|my|our|his|her|their|the|a)\b\s*)*(?:birthday|bday|anniversary)\b"
    r"|\b(\d{1,2})-(\d{1,2})\s*(?:\b(?:is|on|was|at|of|my|our|his|her|their|the|a)\b\s*)+(?:birthday|bday|anniversary)\b)",
    re.IGNORECASE,
)
_MONTHS_PAT = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)"
_EN_WORD_DATE_RE = re.compile(
    rf"(?:\b({_MONTHS_PAT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b"
    rf"|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTHS_PAT})\.?\b)",
    re.IGNORECASE,
)


_BIRTH_NAME = r"[^\W\d_]{1,12}"
_BIRTH_NAME_EN = rf"{_BIRTH_NAME}(?: {_BIRTH_NAME})?"
_BIRTHDAY_TODAY_RE = re.compile(
    rf"(?:(?:({_BIRTH_NAME})?今天[过過]?生日|今天是?({_BIRTH_NAME})的?生日"
    rf"|({_BIRTH_NAME})的?生日是今天|生日快[乐樂]({_BIRTH_NAME}))(?:了|啦)?"
    rf"|(?:(?:今日|きょう)は(?:({_BIRTH_NAME})の)?誕生日|({_BIRTH_NAME})の誕生日は今日)(?:です|だ)?"
    rf"|today is (?:my|({_BIRTH_NAME_EN})['’]s) birthday"
    rf"|(?:my|({_BIRTH_NAME_EN})['’]s) birthday is today|happy birthday ({_BIRTH_NAME_EN}))"
    r"[。.!！]*",
    re.IGNORECASE,
)
_NOT_BIRTH_NAME = re.compile(r"[不没是买给送聊说忘歌问吗誰沒買給說問嗎]|だれ|not|if|song", re.IGNORECASE)


def _birthday_today(body: str) -> bool:
    """A mention inside a longer sentence cannot establish a recurring date."""
    match = _BIRTHDAY_TODAY_RE.fullmatch(body)
    if not match:
        return False
    name = next((part for part in match.groups() if part), "")
    return not name or (len(name) <= 12 and name.replace(" ", "").isalpha() and not _NOT_BIRTH_NAME.search(name))


def find_upcoming_celebrations(
    memories: Iterable[str], now: datetime, locale: str | None = None
) -> list[str]:
    """从长期记忆中识别与当前日期（今天或明天）吻合的生日/重要纪念日，支持中英文格式。"""
    if not memories:
        return []
    matches: list[str] = []
    today_m, today_d = now.month, now.day
    tomorrow = now + timedelta(days=1)
    tm_m, tm_d = tomorrow.month, tomorrow.day

    loc = normalize_locale(locale)
    is_en = loc == "en"
    keywords = (
        "生日",
        "纪念日",
        "周年",
        "生诞",
        "birthday",
        "bday",
        "anniversary",
        "born",
        "celebration",
    )

    for mem in memories:
        clean = (mem or "").strip()
        clean_lower = clean.lower()
        if not clean or not any(k in clean_lower for k in keywords):
            continue

        clean_body = clean
        hdr = ""
        if clean_body.startswith("[") and "]" in clean_body:
            b_end = clean_body.find("]")
            hdr = clean_body[1:b_end]
            if any(c.isdigit() for c in hdr) and ("-" in hdr or "/" in hdr):
                clean_body = clean_body[b_end + 1 :].strip()
        m_month, m_day = None, None

        # 1. Prioritize Chinese birthday and celebration patterns when Chinese markers exist
        if any(cn_k in clean_body for cn_k in ("生日", "纪念日", "周年", "生诞")):
            m = _BIRTHDAY_RE.search(clean_body)
            if m:
                date_str = m.group(1) or (m.group(2) if m.lastindex and m.lastindex >= 2 else None)
                md_match = _MONTH_DAY_RE.search(date_str)
                if md_match:
                    with contextlib.suppress(TypeError, ValueError):
                        cand_m, cand_d = int(md_match.group(1)), int(md_match.group(2))
                        if 1 <= cand_m <= 12 and 1 <= cand_d <= 31:
                            m_month, m_day = cand_m, cand_d

        # 2. Parse English numeric dates with MM/DD and DD/MM tolerance anchored near celebration keywords
        if m_month is None:
            num_m = _EN_NUM_DATE_RE.search(clean_body)
            if num_m:
                g1, g2 = next(
                    (
                        (a, b)
                        for a, b in zip(num_m.groups()[::2], num_m.groups()[1::2], strict=False)
                        if a and b
                    ),
                    (None, None),
                )
                if g1 and g2:
                    with contextlib.suppress(ValueError, TypeError):
                        p1, p2 = int(g1), int(g2)
                        if 1 <= p1 <= 12 and 1 <= p2 <= 31:
                            m_month, m_day = p1, p2
                        elif 1 <= p2 <= 12 and 1 <= p1 <= 31:
                            m_month, m_day = p2, p1

        # 3. Parse English word dates (October 15th or 15th October)
        if m_month is None:
            w_m = _EN_WORD_DATE_RE.search(clean_body)
            if w_m:
                if w_m.group(1) and w_m.group(2):
                    mon_str = w_m.group(1).rstrip(".").lower()
                    if mon_str in _MONTH_NAME_MAP:
                        with contextlib.suppress(ValueError, TypeError):
                            cand_d = int(w_m.group(2))
                            if 1 <= cand_d <= 31:
                                m_month, m_day = _MONTH_NAME_MAP[mon_str], cand_d
                elif w_m.group(3) and w_m.group(4):
                    mon_str = w_m.group(4).rstrip(".").lower()
                    if mon_str in _MONTH_NAME_MAP:
                        with contextlib.suppress(ValueError, TypeError):
                            cand_d = int(w_m.group(3))
                            if 1 <= cand_d <= 31:
                                m_month, m_day = _MONTH_NAME_MAP[mon_str], cand_d

        # An explicit date wins. The short forms allow no digits in a name.
        if m_month is None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", hdr) and _birthday_today(clean_body):
            with contextlib.suppress(ValueError):
                recorded = datetime.fromisoformat(hdr)
                m_month, m_day = recorded.month, recorded.day

        if m_month is None or m_day is None:
            continue

        if m_month == today_m and m_day == today_d:
            if is_en:
                matches.append(
                    f"Today is: {clean} (Warmly wish them a happy birthday/anniversary in your reply!)"
                )
            else:
                matches.append(
                    f"今天正是：{clean}（可以在回复中自然真诚地道一声生日/纪念日快乐！）"
                )
        elif m_month == tm_m and m_day == tm_d:
            if is_en:
                matches.append(
                    f"Tomorrow is: {clean} (Feel free to offer advance warm wishes if the topic comes up)"
                )
            else:
                matches.append(f"明天即将到来：{clean}（如果聊到相关话题，可以顺口提前送上祝福）")
    return matches


def build_system_prompt(
    *,
    bot_name: str,
    chat_title: str,
    roster: list[dict],
    memories: list[str],
    now: datetime | None = None,
    tone: str = DEFAULT_TONE,
    tz: Zone = 8.0,
    react_list: str = DEFAULT_REACT_LIST,
    muted_names: Iterable[str] = (),
    self_look: str = "",
    self_title: str = "",
    self_state: str = "",
    taboos: dict[str, str] | None = None,
    celebrations: list[str] | None = None,
    locale: str | None = None,
    mood_tint: str = "",
    private: bool = False,
) -> SystemPrompt:
    """组装系统提示词；静态基准块置前以提升前缀缓存命中，动态与印象段落统一置后，完整支持多语言。

    The result has its parts by name (`SystemPrompt.parts`), in their order. The stable parts come
    first: they do not change between the replies of a chat. The names: `persona`, `identity`,
    `guidance`, `muted` (stable), then `taboos`, `celebrations`, `roster`, `memories`, `state`,
    `mood_tint`, `scene`. A part with no text is not there; `persona`, `guidance` and `scene` always are.
    """
    active_loc = normalize_locale(locale)
    parts: list[tuple[str, str]] = [
        ("persona", "\n".join([core_persona(bot_name, tone, react_list, locale=active_loc), FELT_RULE_EN, QUIET_RULE_EN])),
    ]

    now = now or datetime.now(zone_of(tz))

    if self_look or self_title:
        look = i18n_t("persona_identity_look", locale=active_loc, look=self_look) if self_look else ""
        identity = "\n" + i18n_t("persona_identity_heading", locale=active_loc)
        identity += i18n_t("persona_identity_name", locale=active_loc, name=bot_name, look=look)
        if self_title:
            identity += i18n_t("persona_identity_title", locale=active_loc, title=self_title)
        identity += i18n_t("persona_identity_note", locale=active_loc)
        parts.append(("identity", identity))

    guidance = ("persona_atmosphere", "persona_referencing", "persona_context", "persona_remember")
    parts.append(("guidance", "\n".join("\n" + i18n_t(key, locale=active_loc) for key in guidance)))

    muted = [name for name in muted_names if name]
    if muted:
        names = i18n_t("persona_muted_sep", locale=active_loc).join(muted)
        parts.append(("muted", "\n" + i18n_t("persona_muted", locale=active_loc, names=names)))

    # The parts above do not change between replies; the parts below can (the cache breakpoint).
    stable = frozenset(name for name, _ in parts)

    if taboos:
        taboo_lines = ["\n" + i18n_t("persona_taboo_heading", locale=active_loc)]
        for t_topic, t_reason in taboos.items():
            taboo_lines.append(i18n_t("persona_taboo_line", locale=active_loc, topic=t_topic, reason=t_reason))
        taboo_lines.append(i18n_t("persona_taboo_note", locale=active_loc))
        parts.append(("taboos", "\n".join(taboo_lines)))

    if celebrations:
        celeb_lines = ["\n" + i18n_t("persona_celebration_heading", locale=active_loc)]
        celeb_lines.extend(f"- {c}" for c in celebrations)
        celeb_lines.append(i18n_t("persona_celebration_note", locale=active_loc))
        parts.append(("celebrations", "\n".join(celeb_lines)))

    if roster:
        lines = [i18n_t("persona_roster_header", locale=active_loc)]
        for person in roster:
            name = person.get("name") or i18n_t("persona_roster_someone", locale=active_loc)
            count = int(person.get("msg_count") or 0)
            note = (person.get("note") or "").strip()
            hidden = (person.get("hidden_note") or "").strip()
            aff = person.get("affinity")
            bond = ""
            if aff is not None:
                try:
                    aff_int = int(aff)
                    if aff_int != 50:
                        tier_label, _ = affinity_tier(aff_int, count, locale=active_loc)
                        bond = i18n_t("persona_roster_bond", locale=active_loc, tier=tier_label)
                except (TypeError, ValueError):
                    pass
            if note and hidden:
                full_note = i18n_t("persona_roster_private", locale=active_loc, note=note, hidden=hidden)
            else:
                full_note = note or hidden or i18n_t("persona_roster_unknown", locale=active_loc)
            lines.append(
                i18n_t(
                    "persona_roster_line",
                    locale=active_loc,
                    name=name,
                    bucket=_count_bucket_localized(count, locale=active_loc),
                    bond=bond,
                    note=full_note,
                )
            )
        parts.append(("roster", "\n".join(lines)))

    if memories:
        lines = ["\n" + i18n_t("persona_memories_heading", locale=active_loc)]
        lines.extend(f"- {m}" for m in memories)
        lines.append(i18n_t("persona_memories_note", locale=active_loc))
        parts.append(("memories", "\n".join(lines)))

    if self_state:
        parts.append(("state", f"\n{i18n_t('persona_state_heading', locale=active_loc)}\n{self_state.strip()}"))
    if mood_tint:
        parts.append(("mood_tint", f"\n{mood_tint.strip()}"))
    weekdays = _WEEKDAYS_BY_LOCALE.get(active_loc, _WEEKDAYS_ZH)
    scene = "\n" + i18n_t(
        "persona_scene", locale=active_loc, time=_time_bucket(now), weekday=weekdays[now.weekday()]
    )
    # A private chat is not a group: its "title" is the name of the other person (2026-11-11).
    if chat_title:
        scene += i18n_t(
            "persona_scene_private" if private else "persona_scene_group", locale=active_loc, title=chat_title
        )
    scene += i18n_t("persona_scene_mood_private" if private else "persona_scene_mood", locale=active_loc)
    parts.append(("scene", scene))
    return join_system_prompt(parts, stable)


# ------------------------------------------------------------------- turn builder


# The name of a speaker with no stored name in the transcript of the reply prompt. Model-only text,
# in Chinese as the other words of the transcript ("回复", "[发图]"), in each locale.
TRANSCRIPT_NO_NAME = "某人"


def _reply_prefix(row: dict) -> str:
    """`（回复 老王：…）` for a row that was itself a reply."""
    name = name_to_show(row.get("reply_to_name") or "")
    text = (row.get("reply_to_text") or "").strip()
    if not name and not text:
        return ""
    return f"（回复 {name or TRANSCRIPT_NO_NAME}：{text or '读不到内容'}）"


def _reaction_suffix(row: dict) -> str:
    """渲染行级 Reaction 聚合标签（如 `（群友点了 ❤️ 2）`）；圆括号便于出站安全剥除。"""
    items = row.get("reactions") or []
    if not items:
        return ""
    # items shape: [(emoji, count), ...]
    formatted = [f"{emoji} {count}" if count > 1 else emoji for emoji, count in items]
    return f"（群友点了 {'，'.join(formatted)}）"


# Historical message reference window (30 mins); expired entries omit anchor indices.
_STALE_ANCHOR_SECONDS = 1800


def _is_fresh_for_anchor(row: dict, now_ts: int) -> bool:
    """判断一条历史消息是否仍在可被引用的新鲜度窗口内（ts 缺失或为 0 的测试桩默认放行）。"""
    if row.get("moved"):
        # A line of before the group became a supergroup has no message in the chat, and the new messages count from 1:
        # its line number would be the number of one of them.
        return False
    if now_ts <= 0:
        return True
    ts = int(row.get("ts") or 0)
    if ts <= 0:
        return True
    return (now_ts - ts) <= _STALE_ANCHOR_SECONDS


def tail_ref_maps(
    rows: list[dict], index_tail: int, *, now_ts: int = 0
) -> tuple[dict[int, dict], dict[int, dict]]:
    """返回 (按 message_id, 按行号) 双映射表；真实 ID 索引未超期历史行以防过时追溯。"""
    if not rows:
        return {}, {}
    # Use latest historical timestamp as baseline if now_ts is omitted.
    # Expired messages beyond 30 minutes are excluded from anchor candidates.
    ref_ts = now_ts if now_ts > 0 else int(rows[-1].get("ts") or 0)
    by_mid: dict[int, dict] = {}
    for row in rows:
        if not _is_fresh_for_anchor(row, ref_ts):
            continue
        mid = int(row.get("message_id") or 0)
        if mid > 0:
            by_mid[mid] = row

    by_index: dict[int, dict] = {}
    if index_tail > 0:
        start = max(0, len(rows) - index_tail)
        for offset, row in enumerate(rows):
            if offset >= start and _is_fresh_for_anchor(row, ref_ts):
                by_index[offset - start + 1] = row
    return by_mid, by_index


def _clock_tag(row: dict, tz: Zone) -> str:
    """生成行级固定日历时间戳（当天 `[HH:MM]`，跨天带完整日期），保证前缀缓存稳定。"""
    ts = int(row.get("ts") or 0)
    if ts <= 0:
        return ""
    zone = zone_of(tz)
    at = datetime.fromtimestamp(ts, zone)
    if at.date() == datetime.now(zone).date():
        return f"[{at:%H:%M}] "
    return f"[{at:%Y-%m-%d %H:%M}] "


def format_transcript(
    rows: list[dict],
    bot_name: str,
    self_names: Iterable[str] | None = None,
    index_tail: int = 0,
    tz: Zone = 8.0,
    now_ts: int = 0,
    private: bool = False,
) -> list[dict]:
    """将存储的聊天记录行转换为会话消息列表，支持别名角色对齐、尾段编号锚定与时间戳。"""
    aliases = {bot_name, *(self_names or ())}
    start = max(0, len(rows) - index_tail) if index_tail > 0 else len(rows)
    ref_ts = now_ts if now_ts > 0 else (int(rows[-1].get("ts") or 0) if rows else 0)
    out: list[dict] = []
    prev_ts = 0
    for offset, row in enumerate(rows):
        cur_ts = int(row.get("ts") or 0)
        gap_divider = ""
        if prev_ts > 0 and cur_ts > prev_ts and (cur_ts - prev_ts) >= 3600:
            hours = (cur_ts - prev_ts) / 3600.0
            gap_divider = i18n_t("persona_gap_private" if private else "persona_gap_group", hours=f"{hours:.1f}") + "\n"
        if cur_ts > 0:
            prev_ts = cur_ts

        tag = ""
        if offset >= start:
            if _is_fresh_for_anchor(row, ref_ts):
                mid = int(row.get("message_id") or 0)
                number = f"#{mid})" if mid > 0 else f"#{offset - start + 1})"
                tag = f"{number} {_clock_tag(row, tz)}"
            else:
                tag = _clock_tag(row, tz)
        if gap_divider:
            tag = f"{gap_divider}{tag}"
        who = row.get("name") or TRANSCRIPT_NO_NAME
        body = (row.get("text") or "").strip()
        kind = row.get("kind") or "text"
        if not body:
            if kind == "sticker":
                body = "[发表情包]"
            elif kind == "photo":
                body = "[发图]"
            else:
                # A clip, a file or a voice note is still worth remembering.
                body = "[媒体]"
        react_tag = _reaction_suffix(row)
        if who in aliases:
            # Bot own prior messages retain reference pointers to clarify contextual conversation targets.
            # She knows which line she said aloud. As a note of more than 4 characters in round brackets, a copy of
            # it in an answer does not go out (`reply_parse`).
            spoken = "（用语音说的）" if kind == "voice" else ""
            entry = {
                "role": "assistant",
                "content": f"{tag}{_reply_prefix(row)}{body}{spoken}{react_tag}",
            }
        else:
            # Who this line was answering is part of what the message means.
            entry = {
                "role": "user",
                "content": f"{tag}{who}{_reply_prefix(row)}：{body}{react_tag}{row.get('link_note') or ''}",
            }
        # Adhere to Chat API contract by consolidating adjacent identical role messages into single turns.
        if out and out[-1]["role"] == entry["role"]:
            out[-1]["content"] += "\n" + entry["content"]
        else:
            out.append(entry)
    return out


def normalize_chat_messages(messages: list[dict]) -> list[dict]:
    """规整会话消息以满足提供商轮次契约：合并相邻同角色并确保严格交替与 user 收口。"""
    if not messages:
        return []

    system_msgs: list[dict] = []
    dialog_msgs: list[dict] = []
    in_system_head = True

    for m in messages:
        role = str(m.get("role", "")).strip().lower()
        if in_system_head and role == "system":
            system_msgs.append(dict(m))
        else:
            in_system_head = False
            dialog_msgs.append(dict(m))

    if not dialog_msgs:
        return system_msgs

    # 1. Ensure initial non-system message role is user.
    if dialog_msgs[0].get("role") != "user":
        dialog_msgs.insert(0, {"role": "user", "content": "[接前序对话]"})

    # 2. Consolidate adjacent identical role messages to guarantee strict alternating sequence.
    merged: list[dict] = []
    for m in dialog_msgs:
        if merged and merged[-1].get("role") == m.get("role"):
            prev = str(merged[-1].get("content") or "")
            curr = str(m.get("content") or "")
            if prev and curr:
                merged[-1]["content"] = f"{prev}\n{curr}"
            elif curr:
                merged[-1]["content"] = curr
        else:
            merged.append(dict(m))

    # 3. Guarantee conversation closes with a user turn.
    if merged and merged[-1].get("role") != "user":
        merged.append({"role": "user", "content": "[请继续]"})

    return system_msgs + merged
