"""Decide whether a line is worth a reply.

The gate used to be a flat coin flip, so a quiet room heard from the bot at
random and a busy one got the same odds. MaiBot's `reply_necessity` splits the
decision into parts (are we addressed, is it a question, how long has the bot
been quiet, how much has it already said) and adds them up, so the odds follow
the room instead of a constant.

The score is advisory: `handlers` still keeps the tuned probability as the
baseline path. Past the threshold the odds ramp up to certainty rather than
jumping there, so no single term can make the coin flip irrelevant.
"""

from __future__ import annotations

import itertools
import math
import re

# A trailing question mark covers most of it; Chinese often drops the mark and
# ends on a particle instead.
_QUESTION_RE = re.compile(r"[?？]\s*$|(?:吗|呢|么)\s*[?？]?\s*$")

# Asking for a hand.
_REQUEST_TERMS = ("帮我", "帮忙", "能不能", "可以吗", "要不要", "教我", "给我讲")

# Asking for a judgement.
_OPINION_TERMS = ("你觉得", "怎么看", "哪个好", "选哪", "推荐", "值不值", "是不是")
_INQUIRY_TERMS = (
    "怎么", "为什么", "为啥", "咋回事", "咋整", "多少", "哪个", "哪儿", "哪里",
    "谁有", "能不能", "可以不", "有没有", "如何", "求教", "请问",
)
_CELEBRATION_SELF_TERMS = (
    "我生日", "今天生日", "过生日", "今天我生日", "祝我生日", "生快", "今天破壳", "长了一岁",
)

# Competing assistant mention pattern: matches queries explicitly addressing other models
_OTHER_ASSISTANT_RE = re.compile(
    r"^[@](?:DeepSeek|ChatGPT|GPT|Grok|豆包|千问|通义千问|元宝|通义|Kimi|Claude|文心一言|文心|Copilot|Gemini)\b|"
    r"^[@]?(?:DeepSeek|ChatGPT|GPT|Grok|豆包|千问|通义千问|元宝|通义|Kimi|Claude|文心一言|文心|Copilot|Gemini)[，,:：、]|"
    r"^[@]?(?:DeepSeek|ChatGPT|GPT|Grok|豆包|千问|通义千问|元宝|通义|Kimi|Claude|文心一言|文心|Copilot|Gemini)\s+(?:帮|请|查|写|算|做|问|告|怎|能|可|教|给|tell|show|explain|help|what|how|why|can|could|please|generate|write|translate|summarize)",
    re.IGNORECASE,
)

# Lines that carry nothing of their own. A burst of these is noise.
_SHORT_REACTIONS = {
    "哈哈", "哈哈哈", "哈哈哈哈", "草", "笑死", "好", "嗯", "啊", "哦",
    "6", "666", "?", "？", "。", "...", "。。", "顶", "同上", "+1", "绷",
}

_FILLER_CHARS = set("哈草笑死好嗯啊哦6?？。.!！…~")


def is_short_reaction_batch(text: str) -> bool:
    """True when the line is nothing but a filler reaction."""
    body = " ".join((text or "").split())
    if not body:
        # An empty line carries nothing, but it is not a filler burst either,
        # so it must not take the noise penalty.
        return False
    if body in _SHORT_REACTIONS:
        return True
    # Arbitrary length laughters and pure punctuations are treated as fillers.
    return len(body) <= 8 and all(ch in _FILLER_CHARS for ch in body)


def is_question(text: str) -> bool:
    return bool(_QUESTION_RE.search((text or "").strip()))


def is_other_assistant_call(text: str) -> bool:
    """True when the line starts by explicitly addressing another known AI assistant."""
    body = " ".join((text or "").split())
    return bool(_OTHER_ASSISTANT_RE.search(body))


_UTTERANCE_OPENERS = frozenset({
    "说起来",
    "话说",
    "话说回来",
    "对了",
    "突然想到",
    "突然想起",
    "突然发现",
    "讲个笑话",
    "有一说一",
    "老实说",
    "说实话",
    "顺便一提",
    "顺带一提",
    "仔细想想",
    "说个事",
    "问个事",
})


def is_incomplete_utterance_opener(text: str) -> bool:
    """True when the line is only a conversational opener waiting for the user's next sentence."""
    cleaned = (text or "").strip(" \t\r\n，,。.~～…:：!！?？")
    return bool(cleaned and cleaned in _UTTERANCE_OPENERS)


_FOLLOWUP_PREFIXES: tuple[str, ...] = (
    "那",
    "所以",
    "可是",
    "不过",
    "既然这样",
    "照这么说",
    "这么说",
    "然后",
    "后来",
    "还有",
    "那么",
    "话说那",
)
_FOLLOWUP_SUFFIX_RE = re.compile(r"呢[?？]?\s*$")


def is_followup_utterance(text: str) -> bool:
    """True when the line starts with a conversational follow-up connective or ends on a short followup particle."""
    cleaned = (text or "").strip()
    if len(cleaned) < 3:
        return False
    if cleaned.startswith(_FOLLOWUP_PREFIXES):
        return True
    return len(cleaned) <= 12 and bool(_FOLLOWUP_SUFFIX_RE.search(cleaned))


_SHUTUP_TERMS: tuple[str, ...] = (
    "别说了",
    "不要说了",
    "别说话",
    "不要说话",
    "闭嘴",
    "先别说",
    "你先别说",
    "退下",
    "别吵",
    "安静点",
    "别插嘴",
    "少管闲事",
    "闭麦",
    "消停会",
    "别吭声",
)
_SHUTUP_STARTS: tuple[str, ...] = (
    "停停",
    "停一下",
    "稍等下别说",
    "别乱说",
    "先别乱说",
    "去去去别",
    "去去去，别",
    "去去去,别",
)


def is_shutup_directive(text: str) -> bool:
    """True when the message tells the bot to shut up or stop interjecting."""
    cleaned = (text or "").strip().lower()
    if not cleaned or len(cleaned) > 30:
        return False
    return cleaned.startswith(_SHUTUP_STARTS) or any(term in cleaned for term in _SHUTUP_TERMS)


# A good night to the chat. Each pattern matches one whole part of the line, so `晚安是什么意思`, `没说晚安` and
# `a good night's sleep` are not one. She reads the line too, and can still pass.
_NIGHT_QUOTED_RE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"|《[^》]*》")
_NIGHT_TO = r"(?:大家|各位|诸位|諸位|你们|你們|群友们?|朋友们|家人们|宝宝们|宝贝们|小伙伴们)"
_NIGHT_PART_RES = (
    # 晚安 with a name or a particle before or after it. `今晚安排`, `晚安静`, `晚安红包` and `求晚安` are other words.
    re.compile(r"[^没沒不说說讲講道叫回发發的要想昨前每他她它谁誰才是等互求欠收这這个個]{0,6}(?<![今昨傍夜整当當])晚安"
               r"(?![排装裝静靜全稳穩逸利检檢保慰顿頓宁寧抚撫置理定])(?!.*(?:红包|紅包|贴纸|貼紙|表情|在哪|[个個]鬼|不存在|什么|什麼|没有|沒有|心情))"
               r"[^吻故歌曲信语語图圖照视視打是的吗嗎么麼呢说說词詞诗詩文]{0,8}"),
    re.compile(r"(?:再|提前|先|来|來)*(?:(?:跟|和|给|給)?(?:" + _NIGHT_TO + r"|群里|群裡))?(?:再|先)?[说說道](?:一?[声聲个個句])?晚安[了啦喵呀哦噢喔]*"),
    # The writer goes to bed now, as in `我先去睡了`.
    re.compile(r"(?:那么|那麼|那|好了|好|行|我们|我們|我|俺|就|先|也|得|该|該|要|去|准备|準備|滚去|滾去|洗洗|洗漱|下线|下線"
               r"|(?:不行|不聊|[撑撐扛熬]不住|困死?|睏|累死?|溜)了|拜拜)*"
               r"(?:(?:睡觉觉|睡觉|睡覺|碎觉|碎覺|睡)[去了啦咯喽嘍囉喵哦噢喔呀啊惹噜嚕]+)+(?:" + _NIGHT_TO + r"|拜拜)?"),
    re.compile(r"(?:睡觉|睡覺){2,}"),
    re.compile(r"(?:(?:ok|okay|alright|well|anyway|and|so|have a|say)\s+)*"
               r"(?:go+d\s?ni(?:ght|te)|g'?night|gn|nite|night[\s-]?night|nighty[\s-]?night|sweet dreams|sleep (?:well|tight)"
               r"|night(?=\s+(?:all|guys|everyone|everybody|folks|yall|y'all|chat|fam)\b))"
               r"(?:\s+(?!is\b|was\b|stor|sleep|kiss|light|shift|vision|cream|owl|stand|club|mode|routine|out\b|for\b|at\b|in\b|of\b|to\b)[\w']+){0,4}", re.I),
    re.compile(r"(?:(?:ok|okay|alright|well|anyway|so)\s+)*(?:i\s?'?\s?a?m\s+)?"
               r"(?:off to (?:bed|sleep)|(?:going|heading) to (?:bed|sleep)|gonna (?:sleep|(?:go|head) to bed)|ima sleep|(?:bed)?time (?:for bed|to sleep)|bedtime(?: for me)?)"
               r"(?:\s+now)?(?:\s+(?:all|guys|everyone|everybody|folks|yall|y'all))?", re.I),
    re.compile(r"(?:それでは|では|じゃあ|じゃ|みんな|みなさん|皆さん|もう|お先に|先に|\s)*(?:おやすみ|お休み)"
               r"(?:なさいませ|なさい|なさーい|みんな|にゃん?|[ねよーw\s])*"),
    re.compile(r"(?:それでは|では|じゃあ|じゃ|もう|そろそろ|お先に|先に|今日は|眠いから|疲れたから|私|俺|僕|は|も|\s)*"
               r"(?:寝|ね)(?:ます|よう|よっと|とく|る)(?:かな|[ねわよかぞーw])*"),
)
# `他说，晚安` tells what somebody said. `明天再说，晚安` and `话不多说，晚安` do not.
_NIGHT_TOLD_RE = re.compile(r"(?<![多再不用先别別])[说說讲講]$")
_NIGHT_MAX_CHARS = 120


def is_good_night(text: str) -> bool:
    """True when a line says good night to the chat, or that its writer goes to bed now. A question is not one."""
    line = (text or "").strip()
    if not line or len(line) > _NIGHT_MAX_CHARS or "?" in line or "？" in line:
        return False
    line = _NIGHT_QUOTED_RE.sub(" x ", line)
    # A part ends at each mark. In Chinese and Japanese a space ends a part too.
    parts = [part.strip() for part in re.split(r"[^\w\s'’-]+|\n", line.replace("’", "'")) if part.strip()]
    words = [word for part in parts for word in part.split()]
    told = {after for row in (parts, words) for before, after in itertools.pairwise(row) if _NIGHT_TOLD_RE.search(before)}
    found = [part for part in (*parts, *(word for word in words if not word.isascii())) if part not in told]
    return any(rule.fullmatch(part) for part in found for rule in _NIGHT_PART_RES)


_LOW_INFO_EXACT = frozenset({
    "1", "11", "111", "1111",
    "2", "22", "222", "233", "2333", "23333",
    "6", "66", "666", "6666",
    "草", "草草", "草草草",
    "喵", "喵喵",
    "哈", "哈哈", "哈哈哈", "哈哈哈哈",
    "w", "ww", "www", "wwww",
    "h", "hh", "hhh", "hhhh",
    "d", "dd",
    "ok", "k", "kk",
    "收到", "好", "好的", "行",
})
_PUNCT_CHARS = frozenset("？?！!。.~～…，,、；;：:^`'\"-_/\\*+=")


def is_low_information_chatter(text: str) -> bool:
    """True when the message is a low-information punctuation burst or filler token."""
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    if cleaned in _LOW_INFO_EXACT:
        return True
    if len(cleaned) <= 6 and all(ch in _PUNCT_CHARS for ch in cleaned):
        return True
    return len(cleaned) == 1 and not ("\u4e00" <= cleaned <= "\u9fa5")


def reply_necessity(
    *,
    text: str,
    has_at: bool = False,
    has_mention: bool = False,
    is_group: bool = True,
    focus_active: bool = False,
    pending: int = 0,
    pressure_pending: int = 12,
    silence_seconds: float = 0.0,
    self_ratio: float = 0.0,
    affinity: int = 50,
    chat_silence_seconds: float = 0.0,
    has_slang_hit: bool = False,
) -> int:
    """Score one line. Zero means no reason at all, 80 or more is a clear yes."""
    body = " ".join((text or "").split())
    if is_group and not has_at and not has_mention and is_other_assistant_call(body):
        # The message calls another AI assistant and does not @ or name the bot: stay out.
        return 0
    if is_group and not has_at and not has_mention and is_incomplete_utterance_opener(body):
        # A member just typed an opener such as “说起来” or “话说” and is still typing the
        # real point: wait quietly instead of cutting in.
        return 0
    if is_group and not has_at and not has_mention and is_low_information_chatter(body):
        # Pure punctuation or low-information filler (“？”, “111”, “666”, “草”): do not
        # jump in unless the bot was addressed.
        return 0

    if has_at:
        relevance = 100
    elif has_mention:
        relevance = 80
    elif not is_group or focus_active:
        relevance = 40
    else:
        relevance = 0

    content = 0
    if is_question(body):
        content += 15
        # Extra curiosity boost for strong question words or follow-ups (MaiBot "willing" model).
        if any(term in body for term in _INQUIRY_TERMS):
            content += 8
    elif any(term in body for term in _INQUIRY_TERMS):
        content += 8
    if is_followup_utterance(body):
        content += 15
    if any(term in body for term in _REQUEST_TERMS):
        content += 20
    if any(term in body for term in _OPINION_TERMS):
        content += 20
    if any(term in body for term in _CELEBRATION_SELF_TERMS):
        content += 25
    if len(body) >= 120:
        content += 15
    elif len(body) >= 40:
        content += 5
    if is_short_reaction_batch(body):
        content -= 25

    # A room that keeps talking without hearing from the bot builds pressure.
    pressure = 0
    if pressure_pending > 0 and pending > 0:
        ratio = pending / float(pressure_pending)
        if ratio <= 1.0:
            pressure = round(50 * ratio * ratio)
        else:
            pressure = min(100, round(50 + 50 * math.log1p(ratio - 1.0)))

    # The longer the bot has been quiet, the cheaper it is to speak up.
    silence = 0
    if silence_seconds > 0:
        silence = min(30, int(silence_seconds / 120.0))

    # Talking too much already is the one thing worth a penalty.
    penalty = 0
    if self_ratio > 0.25:
        span = 0.60 - 0.25
        penalty = round(25 * min(1.0, (self_ratio - 0.25) / span))

    # Affinity bonus/penalty (MaiBot AFC): besties get a natural boost to interjections,
    # whereas cold relationships lower the urge to chime in uninvited.
    aff_mod = 0
    if affinity >= 90:
        aff_mod = 15
    elif affinity >= 75:
        aff_mod = 10
    elif affinity < 30:
        aff_mod = -15

    # Icebreaker boost after the chat has been quiet for >= 2 hours (MaiBot warmup).
    # The first speaker after a long silence gets the icebreaker boost.
    icebreaker = 0
    if chat_silence_seconds >= 7200 and len(body) >= 2:
        icebreaker = 12

    # Continuity boost for follow-ups inside the focus window (focus_active; MaiBot focus_thread).
    followup = 0
    if focus_active and is_followup_utterance(body):
        followup = 10

    # Boost when the message hits this chat's own slang or in-jokes (AstrBot slang_tracker).
    slang_boost = 10 if (has_slang_hit and len(body) >= 2) else 0

    return max(
        0,
        relevance + content + pressure + silence + aff_mod + icebreaker + followup + slang_boost - penalty,
    )


def pass_probability(
    score: int,
    *,
    threshold: int,
    soft_hi: int,
    base: float,
) -> float:
    """Turn a necessity score into the odds of actually speaking up.

    Below ``threshold`` the tuned ``base`` probability decides, exactly as the
    old coin flip did. At or above it the odds ramp linearly from ``base`` up
    to 1.0 at ``soft_hi``, so a high score still speaks but a single term can
    no longer bypass the roll outright. ``soft_hi <= threshold`` restores the
    old "or" gate, where reaching the threshold passed unconditionally.
    """
    if base <= 0.0:
        return 0.0
    if score < threshold:
        return base
    if soft_hi <= threshold:
        return 1.0
    ratio = min(1.0, (score - threshold) / float(soft_hi - threshold))
    return base + (1.0 - base) * ratio


class RepeatDetector:
    """Tells when members say one line after the other, word for word: the second member starts it (Koishi/MaiBot
    repeat pattern). Three members with one exact line in a row almost never occur in a small group."""

    def __init__(self, *, min_repeats: int = 2, cooldown_seconds: float = 300.0):
        self._min_repeats = max(2, min_repeats)
        self._cooldown = max(30.0, cooldown_seconds)
        self._last_text: str = ""
        self._last_at: float = 0.0
        self._topic: int = 0
        #: When the first line of the row came.
        self.started: float = 0.0
        self._speakers: set[int] = set()
        self._echoed_texts: dict[str, float] = {}

    def observe(self, user_id: int, text: str, now: float, *, topic: int = 0) -> tuple[bool, str]:
        """Observe incoming line. Returns (should_repeat, repeated_text). A line in another forum topic, or more than
        the cooldown after the line before it, starts a new row."""
        clean = (text or "").strip()
        if topic != self._topic or now - self._last_at > self._cooldown:
            self._last_text = ""
            self._speakers = set()
        self._topic, self._last_at = topic, now
        if not clean or len(clean) > 80:
            self._last_text = ""
            self._speakers.clear()
            return False, ""

        if clean == self._last_text:
            self._speakers.add(user_id)
            if len(self._speakers) >= self._min_repeats:
                last_echo_at = self._echoed_texts.get(clean, 0.0)
                if now - last_echo_at >= self._cooldown:
                    self._echoed_texts[clean] = now
                    # Purge expired cooldowns
                    cutoff = now - self._cooldown
                    self._echoed_texts = {k: v for k, v in self._echoed_texts.items() if v >= cutoff}
                    return True, clean
        else:
            self._last_text = clean
            self._speakers = {user_id}
            self.started = now

        return False, ""

    def release(self, text: str) -> None:
        """Take back the cooldown of an echo that was not sent, so the line can echo later."""
        self._echoed_texts.pop((text or "").strip(), None)


class ArousalTracker:
    """Tracks real-time emotional arousal and group vibe (MaiBot / YesImBot Arousal model).

    Arousal ranges in [0.0, 1.0] with a resting baseline of 0.30.
    Incoming group messages, direct mentions, and reactions push arousal up;
    quiet periods exponentially decay arousal back toward the baseline.
    """

    def __init__(self, *, baseline: float = 0.30, half_life: float = 600.0):
        self._baseline = max(0.0, min(1.0, baseline))
        self._half_life = max(60.0, half_life)
        self._value = self._baseline
        self._last_ts = 0.0

    def _decay(self, now: float) -> None:
        if self._last_ts <= 0.0 or now <= self._last_ts:
            self._last_ts = now
            return
        elapsed = now - self._last_ts
        # Exponential decay toward baseline
        factor = 0.5 ** (elapsed / self._half_life)
        self._value = self._baseline + (self._value - self._baseline) * factor
        self._last_ts = now

    def stimulate(self, delta: float, now: float) -> float:
        """Apply a stimulus (positive or negative) and return the new arousal in [0.0, 1.0]."""
        self._decay(now)
        self._value = max(0.0, min(1.0, self._value + float(delta)))
        return self._value

    def current(self, now: float) -> float:
        """Read current decayed arousal in [0.0, 1.0]."""
        self._decay(now)
        return round(self._value, 3)

    def describe_vibe(self, now: float) -> tuple[str, str]:
        """Return (short_badge, prompt_hint) for current arousal level.

        The badge is for the owner's panel. The hint goes into her reply prompt, so it is English (rule 6)."""
        v = self.current(now)
        if v >= 0.75:
            return f"🔥 兴致高昂 ({v:.0%})", "The group is very lively now, and the others carry you along: you feel keen and active."
        if v >= 0.50:
            return f"⚡ 精神活跃 ({v:.0%})", "The group is in the middle of a lively talk, and you feel awake too."
        if v >= 0.22:
            return f"🌊 平静日常 ({v:.0%})", ""
        return f"🌙 慵懒安静 ({v:.0%})", "The group is very quiet, and you feel a little sleepy and lazy: you talk briefly and casually."


def effective_sticker_chance(
    base_chance: float,
    *,
    arousal: float = 0.30,
    affinity: int = 50,
    is_media_turn: bool = False,
    user_sticker_pref: float = 1.0,
) -> float:
    """Modulate auto-sticker probability based on group arousal, user affinity, and meme battle vibe.

    High arousal (lively vibe), close friendship, or replying to a sticker/animation
    boosts sticker frequency, whereas sleepy/quiet vibes or cold relationships suppress it.
    """
    if base_chance <= 0.0:
        return 0.0
    mult = max(0.1, float(user_sticker_pref))
    if arousal >= 0.70:
        mult += 0.35
    elif arousal >= 0.50:
        mult += 0.15
    elif arousal < 0.22:
        mult -= 0.40

    if affinity >= 85:
        mult += 0.25
    elif affinity >= 70:
        mult += 0.10
    elif affinity < 30:
        mult -= 0.50

    if is_media_turn:
        mult += 0.35

    return round(max(0.0, min(1.0, base_chance * max(0.1, mult))), 4)


def circadian_base_probability(
    base_prob: float,
    *,
    hour: int = 12,
    weekday: int = 0,
) -> float:
    """Modulate baseline interjection probability by circadian rhythm and weekend schedule.

    - Late night / early dawn (01:00 ~ 05:59): scale by 0.35 (quiet sleeping hours).
    - Friday night (weekday == 4, 20:00 ~ 23:59): scale by 1.25 (weekend eve excitement).
    - Weekend daytime/evening (weekday in (5, 6), 10:00 ~ 23:59): scale by 1.20 (relaxed leisure).
    """
    if base_prob <= 0.0:
        return 0.0
    mult = 1.0
    if 1 <= hour <= 5:
        mult = 0.35
    elif weekday == 4 and 20 <= hour <= 23:
        mult = 1.25
    elif weekday in (5, 6) and 10 <= hour <= 23:
        mult = 1.20
    return round(max(0.0, min(1.0, base_prob * mult)), 4)

