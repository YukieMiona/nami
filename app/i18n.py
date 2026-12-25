"""Lightweight internationalization (i18n) dictionary and localization engine.

Provides bilingual translation keys and canned phrases for Chinese (zh) and English (en)
locales, loaded dynamically from JSON catalog files with in-memory fallbacks.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import random
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("tgbot")

# Used when BOT_LOCALE is unset or unknown. Deployments that speak Chinese
# set BOT_LOCALE=zh (see .env.example).
DEFAULT_LOCALE = "en"

# Base fallback catalog embedded for resilience
_BUILTIN_STRINGS: dict[str, dict[str, str]] = {
    "zh": {
        "help_title": "📖 <b>小鲸使用指南与指令说明</b>\n\n你可以直接在群里 @我 聊天，也可以使用以下指令：",
        "panel_title": "🎛️ <b>智能体控制面板</b>\n\n当前状态：",
        "panel_btn_tone": "🎭 性格基调",
        "panel_btn_pacing": "⏱️ 插话节奏",
        "panel_btn_probe": "📡 连通探测",
        "panel_btn_metrics": "📊 监控指标",
        "panel_btn_close": "✖️ 关闭面板",
        "new_topic_reset": "🌱 <b>已开启全新话题</b>\n上下文已重置，直接发消息开始新一轮对话吧。",
        "toast_topic_reset": "🌱 已开启全新话题！之前的对话翻篇啦，现在想聊点什么？",
        "panel_tab_settings": "🎭 人设与节奏",
        "panel_tab_status": "🌊 状态与作息",
        "rank_group_only_hint": "排行榜需要在群聊中查看哦~",
        "rank_denied_alert": "⚠️ 暂无权限查看此排行榜",
        "panel_tab_ops": "🛠️ 运维与数据",
        "probe_report_title": "📡 <b>大模型端点健康与时延探测回执</b>",
        "probe_status_healthy": "正常 (RTT: {rtt_ms:.1f}ms)",
        "probe_status_error": "异常 ({err})",
        "panel_tab_config": "⚙️ 系统配置参数",
        "history_page_content": "第 {page} 页（{count} 条）：\n{lines}\n\n用 /forget_id <编号> 让它忘掉某条",
        "metrics_sampling_card": "📊 <b>Prometheus 指标采样</b>\n<pre>{safe_text}</pre>",
        "status_header": "📊 <b>系统运行状态</b>",
        "metrics_header": "📈 <b>Prometheus 兼容监控指标采样</b>",
        "link_title_wrap": "（{title}）",
        "digest_group_fallback": "群 {chat_id}",
        "digest_recent_period": "近期",
        "digest_item_unit": "条",
        "digest_active_speakers": "当前窗口活跃主力",
        "digest_none": "暂无",
    },
    "en": {
        "help_title": "📖 <b>Telegram Agent · Usage &amp; Commands</b>\n\nMention me in chat to talk, or use the commands below:",
        "panel_title": "🎛️ <b>Agent Control Panel</b>\n\nCurrent Status:",
        "panel_btn_tone": "🎭 Persona Tone",
        "panel_btn_pacing": "⏱️ Pacing",
        "panel_btn_probe": "📡 Diagnostics",
        "panel_btn_metrics": "📊 Metrics",
        "panel_btn_close": "✖️ Close",
        "new_topic_reset": "🌱 <b>New topic started</b>\nContext window has been reset. Say something to start fresh.",
        "toast_topic_reset": "🌱 Context window reset! What would you like to talk about next?",
        "panel_tab_settings": "🎭 Persona and Pacing",
        "panel_tab_status": "🌊 Status and Schedule",
        "rank_group_only_hint": "Leaderboard can only be viewed in group chats.",
        "rank_denied_alert": "⚠️ You do not have permission to view this leaderboard",
        "panel_tab_ops": "🛠️ Operations and Telemetry",
        "probe_report_title": "📡 <b>LLM Endpoint Health &amp; Latency Probe Report</b>",
        "probe_status_healthy": "Healthy (RTT: {rtt_ms:.1f}ms)",
        "probe_status_error": "Unhealthy ({err})",
        "panel_tab_config": "⚙️ System Configuration",
        "history_page_content": "Page {page} ({count} items):\n{lines}\n\nUse /forget_id <id> to forget an entry",
        "metrics_sampling_card": "📊 <b>Prometheus Metrics Sampling</b>\n<pre>{safe_text}</pre>",
        "status_header": "📊 <b>System Runtime Status</b>",
        "metrics_header": "📈 <b>Prometheus Metrics Sample</b>",
        "link_title_wrap": " ({title})",
        "digest_group_fallback": "Group {chat_id}",
        "digest_recent_period": "Recent",
        "digest_item_unit": " msgs",
        "digest_active_speakers": "Active Speakers in Current Window",
        "digest_none": "None",
    },
}

_BUILTIN_CANNED: dict[str, dict[str, tuple[str, ...]]] = {
    "zh": {
        "ping_awake": ("在，喊我干嘛", "活着呢，说吧", "别敲了，人还在", "人在这儿呢"),
        "ping_sleepy": ("嗯……大半夜别敲啦，困死了", "嗯……（翻了个身继续睡）", "呼……在，大半夜的你也没睡啊"),
        "not_owner": ("你谁", "这指令你也敢敲", "你不是她吧，别乱按", "轮不到你问"),
        "scope_group_only": ("这个私聊我看", "回私聊敲，群里不摆这个", "群里不方便，你私聊我"),
        "scope_private_only": ("这个得在群里看", "回群里敲，这儿看不了", "这东西只认群，私聊不算"),
        "forget_usage": ("用法：{cmd} 123，编号从 /memories 里拿", "{cmd} 后面接编号，比如 {cmd} 12", "这么敲：{cmd} 编号"),
        "forget_ok": ("行，#{mid} 这条从现在起不算数了", "忘掉了，#{mid} 我当没见过", "#{mid} 抹了，以后不提这茬"),
        "forget_miss": ("没找到 #{mid}", "哪有 #{mid} 这东西", "#{mid} 不在我这儿，编号自己核一下"),
        "memories_empty": ("这个群还没有长期记忆", "没记住什么，空的", "我这儿关于这个群还是空的"),
        "memories_empty_page": ("第 {page} 页翻不到东西", "翻到第 {page} 页就没了，往前翻翻", "第 {page} 页是空的"),
        "fallbacks": (
            "懒得理你",
            "？",
            "说人话",
            "你自己想",
            "哦",
            "关我啥事",
            "又在发什么疯",
        ),
        "welcomes": (
            "{names}，来了。",
            "欢迎 {names}，随便坐。",
            "哟，{names} 也来了。",
        ),
    },
    "en": {
        "ping_awake": ("I'm here, what's up?", "Still alive, go ahead.", "Yeah, listening.", "Right here."),
        "ping_sleepy": ("Zzz... why pinging me in the middle of the night?", "Mmh... let me sleep...", "Still up at this hour?"),
        "not_owner": ("Who are you?", "Admin-only command, hands off.", "You don't have permission.", "Not your call."),
        "scope_group_only": ("Check this in DM.", "Please run this command in private chat.", "DM me for this."),
        "scope_private_only": ("Run this in the group chat.", "This command only works in groups.", "Group only."),
        "forget_usage": ("Usage: {cmd} <id> (get IDs from /memories)", "Provide an ID after {cmd}, e.g., {cmd} 12", "Type: {cmd} <id>"),
        "forget_ok": ("Got it, memory #{mid} is forgotten.", "Erased #{mid} from records.", "#{mid} is cleared."),
        "forget_miss": ("Could not find #{mid}.", "No memory found with ID #{mid}.", "#{mid} does not exist."),
        "memories_empty": ("No long-term memories stored for this group yet.", "Memory corpus is currently empty.", "Nothing remembered here yet."),
        "memories_empty_page": ("Page {page} is empty.", "Nothing on page {page}.", "No more entries on page {page}."),
        "fallbacks": (
            "Too lazy to bother.",
            "?",
            "Speak human.",
            "Figure it out yourself.",
            "Oh.",
            "None of my business.",
            "What are you up to now?",
        ),
        "welcomes": (
            "{names} has arrived.",
            "Welcome {names}, make yourself comfortable.",
            "Hey, {names} is here too.",
        ),
    },
}

# Locale registry: the only place that knows which languages exist.
SUPPORTED_LOCALES: tuple[str, ...] = ("zh", "zh-tw", "ja", "en")
# Native-language labels for pickers (never translated, so anyone can find theirs).
LOCALE_LABELS: dict[str, str] = {
    "zh": "🇨🇳 简体中文",
    "zh-tw": "🇹🇼 繁體中文",
    "ja": "🇯🇵 日本語",
    "en": "🇬🇧 English",
}
# Telegram language codes, BCP 47 tags and words people type after /lang.
_LOCALE_ALIASES: dict[str, str] = {
    "zh": "zh", "zh-cn": "zh", "zh-sg": "zh", "zh-hans": "zh", "cn": "zh", "chinese": "zh",
    "中文": "zh", "简体": "zh", "简体中文": "zh",
    "zh-tw": "zh-tw", "zh-hk": "zh-tw", "zh-mo": "zh-tw", "zh-hant": "zh-tw", "tw": "zh-tw",
    "hk": "zh-tw", "繁体": "zh-tw", "繁體": "zh-tw", "繁體中文": "zh-tw", "正體中文": "zh-tw",
    "ja": "ja", "jp": "ja", "japanese": "ja", "日本語": "ja", "日文": "ja",
    "en": "en", "english": "en", "英文": "en", "英语": "en", "英語": "en",
}


def resolve_locale(code: str | None) -> str | None:
    """Map a language code or name onto a supported locale, or None if unknown."""
    raw = (code or "").strip().lower().replace("_", "-")
    if not raw:
        return None
    if raw in _LOCALE_ALIASES:
        return _LOCALE_ALIASES[raw]
    # zh-Hant-TW / zh-Hans-CN style tags: script subtag decides.
    if raw.startswith("zh-hant"):
        return "zh-tw"
    if raw.startswith("zh-hans"):
        return "zh"
    primary = raw.split("-", 1)[0]
    return _LOCALE_ALIASES.get(primary) if primary != "zh" else "zh"

def stored_locale(read: Any, kind: str, key: Any) -> str | None:
    """The supported locale of a `plans` row (`read` is `Store.plans.get`), or None when there is
    no row or its value is not a supported locale. The language of a chat is the kind
    `chat_locale` with the chat ID as the key; the language of the control app for an owner is
    the kind `panel_locale` with the user ID. An error of the database goes to the caller."""
    saved = read(kind, str(key))
    if isinstance(saved, dict) and saved.get("payload"):
        found = resolve_locale(str(saved["payload"]))
        if found in SUPPORTED_LOCALES:
            return found
    return None


STRINGS: dict[str, dict[str, str]] = {
    "zh": dict(_BUILTIN_STRINGS["zh"]),
    "en": dict(_BUILTIN_STRINGS["en"]),
    "zh-tw": dict(_BUILTIN_STRINGS.get("zh-tw", _BUILTIN_STRINGS["zh"])),
    "ja": dict(_BUILTIN_STRINGS.get("ja", _BUILTIN_STRINGS["en"])),
}

CANNED_I18N: dict[str, dict[str, tuple[str, ...]]] = {
    "zh": dict(_BUILTIN_CANNED["zh"]),
    "en": dict(_BUILTIN_CANNED["en"]),
}

_BUILTIN_CANNED_TONE: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "zh": {
        "normal": {
            "ping_sleepy": (
                "嗯……大半夜别敲啦，困死了",
                "嗯……（翻了个身继续睡）",
                "呼……在，大半夜的你也没睡啊",
            ),
        },
        "savage": {
            "ping_awake": (
                "死不了，少催",
                "催什么催，在听呢",
                "活得好好的，找骂？",
                "敲什么敲，键盘没坏吧",
            ),
            "ping_sleepy": (
                "大半夜敲什么敲，滚去睡觉",
                "闭嘴，我在睡觉，再戳咬你手",
                "没长眼睛看现在几点吗，烦死了",
            ),
            "not_owner": (
                "你谁啊，手别乱摸",
                "键盘烫手就别敲，这不是你能按的",
                "权限狗专属，别凑热闹",
                "轮得到你来对我指手画脚？",
            ),
            "scope_group_only": (
                "大庭广众看这个？滚回私聊去",
                "群里人多眼杂，回私聊敲",
            ),
            "scope_private_only": (
                "私聊没这功能，滚回群里看",
                "这是群指令，别在私聊偷摸敲",
            ),
        },
        "mild": {
            "ping_awake": (
                "在呢，有什么可以帮你的吗？",
                "一直在听哦，慢慢说~",
                "在的呢，今天辛苦啦",
                "随时都在呢~",
            ),
            "ping_sleepy": (
                "嗯……夜深了，也要早点休息呀",
                "呼……小鲸正迷迷糊糊呢，晚安好梦~",
                "嗯……困意上来了呢，抱抱睡吧",
            ),
            "not_owner": (
                "这个是主人专用的功能哦，不可以乱按呢",
                "抱歉呀，这项指令只有管理员可以使用呢",
                "这是私密管理指令哦，不可以随便按呢",
            ),
            "scope_group_only": (
                "这项信息在私聊里看更安全呢，去私聊悄悄告诉我吧",
                "群里看这个容易被刷过去呢，私聊我来发给你~",
            ),
            "scope_private_only": (
                "这个功能需要在群里大家一起看呢~",
                "回群聊里发送就可以看到啦~",
            ),
        },
    },
    "en": {
        "normal": {
            "ping_sleepy": (
                "Zzz... pinging in the middle of the night? Let me sleep...",
                "Mmh... (rolled over and went back to sleep)",
                "Zzz... still awake at this late hour?",
            ),
        },
        "savage": {
            "ping_awake": (
                "Not dead, quit nagging.",
                "What are you rushing for? I'm listening.",
                "Alive and well. Looking for a scolding?",
                "Stop spamming, is your keyboard broken?",
            ),
            "ping_sleepy": (
                "Why pinging late at night? Go to bed.",
                "Shut up, sleeping. Poke me again and I'll bite.",
                "Check what time it is, so annoying.",
            ),
            "not_owner": (
                "Who are you? Hands off.",
                "Drop the keyboard, this isn't for you to press.",
                "Admin only, move along.",
                "Not your place to boss me around.",
            ),
            "scope_group_only": (
                "Viewing this in public? Take it to DMs.",
                "Too many eyes here, run this in DM.",
            ),
            "scope_private_only": (
                "DMs don't have this. Check the group.",
                "This is a group command. Don't whisper here.",
            ),
        },
        "mild": {
            "ping_awake": (
                "Here! How can I help you?",
                "Listening closely, take your time~",
                "Right here, you worked hard today~",
                "Available anytime~",
            ),
            "ping_sleepy": (
                "Mmh... it is late, rest up early~",
                "Zzz... a bit drowsy right now, good night and sweet dreams~",
                "Sleepiness is taking over, have a restful sleep~",
            ),
            "not_owner": (
                "This feature is reserved for the owner~",
                "Sorry, this command is administrator-only~",
                "This is a private administrative tool~",
            ),
            "scope_group_only": (
                "This info is safer in private chat, whisper it to me~",
                "Chat moves too fast here, message me privately~",
            ),
            "scope_private_only": (
                "This feature is designed for group discussion~",
                "Send this in the group chat to view~",
            ),
        },
    },
}

CANNED_TONE_I18N: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "zh": {},
    "en": {},
}

def _resolve_locales_dir() -> Path:
    """Locate the project locales directory from code root."""
    code_root = Path(__file__).resolve().parent.parent
    candidate = code_root / "locales"
    if candidate.is_dir():
        return candidate
    return Path("locales")


def _load_catalog(lang: str, locales_dir: Path) -> None:
    """Stage one locale from builtins plus its JSON file, then promote it in place."""
    # Step 1: Stage complete target catalogs in local scope before mutating active mappings
    target_strings = dict(_BUILTIN_STRINGS.get(lang, {}))
    target_canned = dict(_BUILTIN_CANNED.get(lang, {}))
    target_tones: dict[str, dict[str, tuple[str, ...]]] = {
        t_k: dict(t_v) for t_k, t_v in _BUILTIN_CANNED_TONE.get(lang, {}).items()
    }

    json_file = locales_dir / f"{lang}.json"
    if locales_dir.is_dir() and json_file.is_file():
        try:
            with open(json_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw_strings = data.get("strings", {})
                if isinstance(raw_strings, dict):
                    target_strings.update({str(k): str(v) for k, v in raw_strings.items()})
                raw_canned = data.get("canned", {})
                if isinstance(raw_canned, dict):
                    for k, v in raw_canned.items():
                        if isinstance(v, (list, tuple)):
                            target_canned[str(k)] = tuple(str(x) for x in v)
                raw_tones = data.get("canned_tone", {})
                if isinstance(raw_tones, dict):
                    for tone_name, kinds in raw_tones.items():
                        if isinstance(kinds, dict):
                            # Preserve replacement semantics: if tone is present in JSON,
                            # replace the tone object with JSON kinds instead of merging over built-in kinds.
                            target_tones[str(tone_name)] = {
                                str(k): tuple(str(x) for x in v)
                                for k, v in kinds.items()
                                if isinstance(v, (list, tuple))
                            }
        except Exception as exc:
            log.warning("Locale not reloaded locale=%s path=%s error=%s: %s", lang, json_file, type(exc).__name__, exc)

    # Step 2: Atomic in-place promotion onto active shared mappings
    s_lang = STRINGS.setdefault(lang, {})
    s_lang.update(target_strings)
    for obsolete_k in set(s_lang.keys()) - set(target_strings.keys()):
        s_lang.pop(obsolete_k, None)

    c_lang = CANNED_I18N.setdefault(lang, {})
    c_lang.update(target_canned)
    for obsolete_k in set(c_lang.keys()) - set(target_canned.keys()):
        c_lang.pop(obsolete_k, None)

    tone_lang = CANNED_TONE_I18N.setdefault(lang, {})
    for t_k, t_v in target_tones.items():
        inner = tone_lang.setdefault(t_k, {})
        inner.update(dict(t_v))
        for obsolete_k in set(inner.keys()) - set(t_v.keys()):
            inner.pop(obsolete_k, None)
    for obsolete_t in set(tone_lang.keys()) - set(target_tones.keys()):
        tone_lang.pop(obsolete_t, None)



def load_locales() -> None:
    """Load every supported locale (and any extra JSON catalog found on disk)."""
    locales_dir = _resolve_locales_dir()
    langs = list(SUPPORTED_LOCALES)
    if locales_dir.is_dir():
        langs += sorted(f.stem.lower() for f in locales_dir.glob("*.json") if f.stem.lower() not in langs)
    for lang in langs:
        _load_catalog(lang, locales_dir)


def reload_locales() -> None:
    """Reset the runtime override and reload all catalogs from disk."""
    global _OVERRIDE_LOCALE
    _OVERRIDE_LOCALE = None
    load_locales()


_OVERRIDE_LOCALE: str | None = None
_CONTEXT_LOCALE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "context_locale", default=None
)

# Initial catalog hydration
load_locales()


def set_context_locale(locale: str | None) -> None:
    """Explicitly set active per-coroutine request context locale."""
    _CONTEXT_LOCALE.set(normalize_locale(locale) if locale else None)


def get_context_locale() -> str | None:
    """Return active per-coroutine request context locale if set."""
    return _CONTEXT_LOCALE.get()


def set_locale(locale: str | None) -> None:
    """Explicitly set active runtime locale (or clear override if None)."""
    global _OVERRIDE_LOCALE
    _OVERRIDE_LOCALE = locale.lower().strip() if locale else None
    if locale:
        os.environ["BOT_LOCALE"] = _OVERRIDE_LOCALE
    else:
        os.environ.pop("BOT_LOCALE", None)


def get_chat_locale(store: Any, chat_id: int) -> str:
    """Return the normalized locale saved for this chat by /lang, or the default locale."""
    plan_get = getattr(getattr(store, "plans", None), "get", None)
    if plan_get is not None:
        with contextlib.suppress(Exception):
            # A row that is not a locale (`default` from the control app) is no choice.
            saved = stored_locale(plan_get, "chat_locale", chat_id)
            if saved:
                return normalize_locale(saved)
    return normalize_locale(None)


def normalize_locale(locale: str | None = None) -> str:
    """Normalize locale string, dialect subtag, or context override into a canonical catalog key."""
    target = locale.strip() if isinstance(locale, str) else None
    ctx_loc = _CONTEXT_LOCALE.get()
    raw = (
        target
        or ctx_loc
        or _OVERRIDE_LOCALE
        or os.environ.get("BOT_LOCALE", DEFAULT_LOCALE)
        or DEFAULT_LOCALE
    ).lower().strip()
    if raw in STRINGS:
        return raw
    resolved = resolve_locale(raw)
    if resolved in STRINGS:
        return resolved
    # Unknown code: fall back to the deployment's language, then the default.
    bot = resolve_locale(os.environ.get("BOT_LOCALE"))
    return bot if bot in STRINGS else DEFAULT_LOCALE

# Hiragana, katakana, and half-width katakana with its voiced marks (ｱﾘｶﾞﾄｳ).
_KANA_RE = re.compile(r"[\u3040-\u30ff\uff66-\uff9f]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")


def locale_from_text(text: str | None, client: str | None = None) -> str | None:
    """The locale a message is written in, when its script shows it; else None.

    Kana gives "ja". Han only is Chinese or Japanese kanji (了解, 大丈夫), so a
    client language that writes Han (ja, zh, zh-tw) is kept; else it gives the
    deployment's Chinese (BOT_LOCALE zh or zh-tw), else "zh". Text without CJK
    gives None, so the caller keeps its other hints. For private chats (11-08:
    a Chinese message got an English reply because the client was English).
    """
    if not isinstance(text, str) or not text.strip():
        return None
    if _KANA_RE.search(text):
        return "ja"
    if _HAN_RE.search(text):
        own = resolve_locale(client)
        if own in ("ja", "zh", "zh-tw"):
            return own
        bot = resolve_locale(os.environ.get("BOT_LOCALE"))
        return bot if bot in ("zh", "zh-tw") else "zh"
    return None


def her_name(bot_name: str, locale: str) -> str:
    """Her name in the language `locale`. `bot_name` is her Telegram name, one name for all chats: at each start it gets the
    catalog name of BOT_LOCALE, and each language has its own (`小鲸`, `Nami`). Another name is one that a person gave
    her: it is her name in each language."""
    home = resolve_locale(os.environ.get("BOT_LOCALE")) or DEFAULT_LOCALE
    return t("bot_name_fallback", locale=locale) if bot_name in ("", t("bot_name_fallback", locale=home)) else bot_name


def current_locale() -> str:
    """Return active locale, prioritizing runtime override then environment with dialect normalization."""
    return normalize_locale()


def t(key: str, locale: str | None = None, **kwargs: Any) -> str:
    """Translate a UI string key for the target or active locale."""
    loc = normalize_locale(locale)
    table = STRINGS.get(loc, STRINGS.get(DEFAULT_LOCALE, {}))
    template = table.get(key, STRINGS.get(DEFAULT_LOCALE, {}).get(key, key))
    if kwargs:
        try:
            return template.format(**kwargs)
        except Exception:
            return template
    return template


def her_names(bot_name: str, settings: Any) -> set[str]:
    """Her names: her Telegram name, her persona name in each locale, BOT_NAMES and SELF_ALIASES. The parse of an answer
    takes such a name off the start of a bubble (`Nami：`), and with names it keeps another label (`提醒：`)."""
    persona_names = {t("bot_name_fallback", locale=loc) for loc in SUPPORTED_LOCALES}
    return {bot_name, *persona_names, *settings.bot_names, *settings.self_names}


def template_variants(key: str) -> tuple[str, ...]:
    """Raw templates for `key` across every loaded locale, deduplicated.

    Text that is persisted (for example a profile prefix) may have been
    written under any locale, so parsers match against all of them.
    """
    seen: list[str] = []
    for table in STRINGS.values():
        tpl = table.get(key)
        if tpl and tpl not in seen:
            seen.append(tpl)
    return tuple(seen)


# Catalog keys whose values are bracketed media placeholders, either stored with
# a message or rendered for a quoted one. Parsers recognise them in every locale.
MEDIA_TAG_KEYS: tuple[str, ...] = (
    "quote_photo", "quote_photo_caption", "quote_animation", "quote_sticker", "quote_sticker_emoji",
    "quote_video", "quote_video_note", "quote_video_note_dur", "quote_voice", "quote_voice_dur",
    "quote_audio", "quote_audio_info", "quote_file", "quote_file_name", "quote_location",
    "quote_venue_title", "quote_venue_full", "quote_contact", "quote_contact_name", "quote_poll",
    "quote_poll_q", "quote_poll_full", "quote_dice", "quote_dice_val", "quote_fallback_body",
    "tag_photo", "tag_image", "tag_image_note", "tag_animation", "tag_animation_tags",
    "tag_voice_transcript", "tag_message", "tag_forward_hidden",
)


def media_tag_prefixes() -> tuple[str, ...]:
    """Literal leading text of every media tag template in every loaded locale.

    A template that starts with a placeholder has no usable prefix and is skipped,
    so a bare "[" never matches.
    """
    out: list[str] = []
    for key in MEDIA_TAG_KEYS:
        for tpl in template_variants(key):
            head = tpl.split("{", 1)[0] if "{" in tpl else tpl.removesuffix("]")
            head = head.rstrip()
            if len(head) > 1 and head not in out:
                out.append(head)
    return tuple(out)


def bare_media_tags() -> frozenset[str]:
    """Placeholder-free media tags (for example "[Photo]") in every loaded locale."""
    return frozenset(
        tpl for key in MEDIA_TAG_KEYS for tpl in template_variants(key) if "{" not in tpl
    )


def pick_canned(
    kind: str,
    locale: str | None = None,
    tone: str = "normal",
    **kwargs: Any,
) -> str:
    """Pick a randomized canned phrase for the target locale and optional tone."""
    loc = normalize_locale(locale)
    tone_clean = (tone or "normal").strip().lower()

    # Priority 1: locale tone phrases
    tone_cands = CANNED_TONE_I18N.get(loc, {}).get(tone_clean, {}).get(kind)
    if not tone_cands and loc != DEFAULT_LOCALE:
        tone_cands = CANNED_TONE_I18N.get(DEFAULT_LOCALE, {}).get(tone_clean, {}).get(kind)

    # Priority 2: base canned phrases
    if not tone_cands:
        canned_table = CANNED_I18N.get(loc, CANNED_I18N.get(DEFAULT_LOCALE, {}))
        tone_cands = canned_table.get(kind, CANNED_I18N.get(DEFAULT_LOCALE, {}).get(kind, ()))

    if not tone_cands:
        return ""

    choice = random.choice(tone_cands)
    if kwargs:
        try:
            return choice.format(**kwargs)
        except Exception:
            return choice
    return choice


# ---------------------------------------------------------------------------
# Bilingual Term Clustering and Text Semantic Relevance Engine
# ---------------------------------------------------------------------------

_STOP_CHARS = frozenset(
    "的了是在有和就都而及与着或一个我你他她它这那吧吗呢啊呀哦哈嗯唔诶唉"
    "のにはがをでともからまでよりへやねよわさぞぜ"
)

_EN_STOP_WORDS = frozenset(
    {
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "to",
        "of",
        "and",
        "in",
        "that",
        "it",
        "for",
        "on",
        "with",
        "as",
        "do",
        "at",
        "this",
        "by",
    }
)

_STOP_PHRASES = (
    "我觉得",
    "就是说",
    "不是吧",
    "哈哈哈",
    "怎么办",
    "不知道",
    "真的吗",
    "怎么可能",
    "说实话",
    "老实说",
    "为什么",
    "怎么样",
    "没问题",
    "是不是",
    "有没有",
    "そうですね",
    "なるほど",
    "ところで",
)

_BILINGUAL_CONCEPT_CLUSTERS: tuple[tuple[str, ...], ...] = (
    ("root", "ssh", "auth", "sshd", "fail2ban", "密码", "登录", "爆破", "公钥"),
    ("de_cache", "cache", "mirage", "inferno", "dust2", "叉车", "死城之谜", "地图", "铁门", "b门"),
    ("fpv", "大疆", "无人机", "飞控", "禁飞区", "航模", "植保机"),
    (
        "opus",
        "sonnet",
        "claude",
        "gemini",
        "deepseek",
        "dsh",
        "todo",
        "ruff",
        "模型",
        "提示词",
        "回归",
    ),
)


def _purify_clauses(text: str) -> list[str]:
    """剥除口语高频虚词短语并按标点空白切分为纯实词分句列表，防止标点跨界或口水词产生伪高分。"""
    if not text:
        return []
    cleaned = text.lower()
    for phrase in _STOP_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    buf = [" " if (not ch.isalnum() or ch in "哈嗯啊呀啦嘿呵") else ch for ch in cleaned]
    tokens = "".join(buf).split()
    return [t for t in tokens if t not in _EN_STOP_WORDS and not (t.isascii() and len(t) == 1)]


def calculate_text_relevance(query: str, text: str) -> float:
    """计算回复文本与目标候选消息的实词语义契合得分（剔除标点与口语停用词后结合实字重叠、ASCII 整词与双语概念簇加权）。"""
    q_clauses = _purify_clauses(query)
    t_clauses = _purify_clauses(text)
    if not q_clauses or not t_clauses:
        return 0.0
    q_joined = " ".join(q_clauses)
    q_ascii_set = {c for c in q_clauses if c.isascii()}
    q_chars = {ch for c in q_clauses for ch in c if not ch.isascii() and ch not in _STOP_CHARS}
    t_chars = {ch for c in t_clauses for ch in c if not ch.isascii() and ch not in _STOP_CHARS}
    score = float(len(q_chars & t_chars)) * 2.0
    for tc in t_clauses:
        if tc.isascii():
            # Pure ASCII words match on word boundaries to prevent pseudo-collisions on shared suffixes.
            if tc in q_ascii_set or any((not qc.isascii() and tc in qc) for qc in q_clauses):
                score += max(2, min(5, len(tc))) * 8.0
            continue
        for sub_len in (5, 4, 3, 2):
            for i in range(len(tc) - sub_len + 1):
                sub = tc[i : i + sub_len]
                if sub.isascii() or all(ch in _STOP_CHARS for ch in sub):
                    continue
                if sub in q_joined:
                    score += sub_len * 8.0
    q_low = query.lower()
    t_low = text.lower()
    for cluster in _BILINGUAL_CONCEPT_CLUSTERS:
        if any(w in q_low for w in cluster) and any(w in t_low for w in cluster):
            score += 22.0
    return score
