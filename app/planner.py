"""小鲸的日程表与心情系统。

周日 04:00 生成周骨架，每日 04:00 展开当天 48 个半小时槽并生成心情曲线。
系统提示词组装与主动插话门禁依赖此模块。
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import hashlib
import html
import json
import logging
import math
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from .config import local_zone
from .db.plans import PlanStatus
from .events import raised_at
from .holidays import calendar_entry, is_holiday
from .i18n import get_chat_locale, normalize_locale
from .i18n import t as i18n_t
from .llm_types import LLMError
from .local_time import Zone, day_at, zone_of
from .model_json import Refused, parse_object
from .names import mask_muted, mentions_muted
from .prompt_files import prompt_template, with_output_language
from .trace import trace, trace_poll

if TYPE_CHECKING:
    from .db import Store
    from .llm import LLMClient

T = TypeVar("T")

_logger = logging.getLogger("tgbot")

# Mood event decay rate: 4-hour half-life (ln(2) / 4 ≈ 0.1733 per hour), so a mood
# event does not fade within the hour.
MOOD_DECAY = math.log(2) / 4.0

# Sleep limits of one day plan, in half-hour slots of the 48. Decision
# (2026-11-14): a normal rhythm by default, and she still sets her own day plan.
# On 2026-11-14 the model stored a day plan with 48 "Awake" slots, so her own-time
# jobs ran through the whole night. A plan with less than 4 hours (8 slots) or
# more than 14 hours (28 slots) of sleep is not a valid plan.
MIN_SLEEP_SLOTS = 8
MAX_SLEEP_SLOTS = 28
# The night: the longest run of asleep slots (the 48 are a circle, so a night over midnight is one run) has
# at least this many slots (4 hours). Before, only the total was checked, so 4 naps of 2 hours passed.
MIN_NIGHT_SLOTS = 8
# The night ends at this slot or before it (10:00). Decision 2026-11-22: she slept from 04:00 to
# 12:00 or later on 3 days in a row, and her daytime went by asleep. A nap in the day stays allowed.
LATEST_WAKE_SLOT = 20


class SleepRangeError(ValueError):
    """A plan has too little or too much sleep, or no night. `asleep_slots` is the count, `night_slots` the
    longest run."""

    def __init__(self, asleep_slots: int, where: str, night_slots: int = 0, wake_slot: int = 0) -> None:
        super().__init__(
            f"invalid payload: asleep_slots={asleep_slots} (allowed {MIN_SLEEP_SLOTS}..{MAX_SLEEP_SLOTS}) "
            f"night_slots={night_slots} (at least {MIN_NIGHT_SLOTS}) wake_slot={wake_slot} "
            f"(at most {LATEST_WAKE_SLOT}) for {where}"
        )
        self.asleep_slots = asleep_slots
        self.night_slots = night_slots
        self.wake_slot = wake_slot


def _check_sleep(slots: list[dict[str, Any]], where: str) -> None:
    """Raise SleepRangeError unless the plan has 4 to 14 hours of sleep with a night of 4 hours or more that ends
    by 10:00 (`LATEST_WAKE_SLOT`)."""
    asleep, night, wake = _count_asleep(slots), _longest_asleep_run(slots), _wake_slot(slots)
    if not MIN_SLEEP_SLOTS <= asleep <= MAX_SLEEP_SLOTS or night < MIN_NIGHT_SLOTS or wake > LATEST_WAKE_SLOT:
        raise SleepRangeError(asleep, where, night, wake)


def _wake_slot(slots: list[dict[str, Any]]) -> int:
    """The slot in which she wakes from her night: the first awake slot after the longest run of asleep slots.

    The slots 0-7 (00:00-04:00) are the hours after midnight at the end of the day, so a night that ends in them
    ends before the day starts: 0. A plan with no night or no awake slot gives 0 (the other checks catch it)."""
    asleep = _asleep_set(slots)
    if not asleep or len(asleep) == 48:
        return 0
    best = run = 0
    best_end = 0
    for index in range(96):
        if index % 48 in asleep:
            run += 1
            if run > best:
                best, best_end = run, (index + 1) % 48
        else:
            run = 0
    return best_end if best_end >= 8 else 0


def _sleep_ok(slots: list[dict[str, Any]]) -> bool:
    try:
        _check_sleep(slots, "")
    except SleepRangeError:
        return False
    return True


def _asleep_set(slots: list[dict[str, Any]]) -> set[int]:
    """The slots 0-47 that the label or `i` marks as asleep."""
    seen: set[int] = set()
    for item in slots:
        if not isinstance(item, dict):
            continue
        idx = item.get("s")
        if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < 48:
            continue
        if _item_asleep(item):
            seen.add(idx)
    return seen


def _count_asleep(slots: list[dict[str, Any]]) -> int:
    """Number of distinct slots 0-47 that the label or `i` marks as asleep."""
    return len(_asleep_set(slots))


def _longest_asleep_run(slots: list[dict[str, Any]]) -> int:
    """The longest run of asleep slots in a row. Slot 47 is followed by slot 0, so a night over midnight
    (the end of the day and its start) is one run."""
    asleep = _asleep_set(slots)
    if len(asleep) == 48:
        return 48
    best = run = 0
    for index in range(96):
        run = run + 1 if index % 48 in asleep else 0
        best = max(best, run)
    return best


def _day_slots(slots: list) -> list[dict]:
    """Keep valid slots in their own positions. Check sleep on the same 48 slots that are saved.

    A slot with no usable number takes its place in the list. A number that no slot has gets the slot at that place.
    """
    indexed, placed = {}, {}
    for pos, item in enumerate(slots):
        if not isinstance(item, dict):
            continue
        index, text, flag = item.get("s", pos), item.get("t") or item.get("activity"), item.get("i", True)
        if isinstance(index, str) and index.strip().isdecimal() and len(index) < 9:
            index = int(index)
        if isinstance(index, bool) or not isinstance(index, (int, float)):
            index = pos
        if not isinstance(text, str) or not text.strip():
            continue
        if isinstance(flag, str):
            flag = flag.strip().lower() not in ("false", "0", "no", "")
        placed[pos] = {"t": text, "i": bool(flag)}
        if index in range(48):
            indexed[int(index)] = placed[pos]
    if len(slots) != len(placed):
        _logger.warning("Planner dropped field=slots count=%d", len(slots) - len(placed))
    return [{"s": i, **(indexed.get(i) or placed.get(i) or {"t": "日常", "i": True})} for i in range(48)]


def _item_asleep(item: dict[str, Any]) -> bool:
    act = str(item.get("t") or item.get("activity") or "")
    if act.strip():
        return "睡" in act or "sleep" in act.lower()
    return item.get("i") is False

# ---------------------------------------------------------------- planner prompt templates

_BUILTIN_PLANNER_PROMPTS: dict[str, str] = {
    "planner_week": (
        'You are {name}. You have no job and no made-up daily activities. You plan only your sleep rhythm and a baseline mood for each day.\n'
        'You choose when you sleep and wake each day; nobody fixes it for you. A hint, not a rule: you usually go to sleep around midnight, give or take, and sleep about 7 to 9 hours; on a day off or a holiday you can sleep a little longer. A late night, an early morning or a nap is your choice. Every day needs a night of sleep.\n'
        'Each block label is only "Asleep" or "Awake". Never name a job, a commute, a meal or another activity.\n'
        'Strictly output a valid JSON object matching this schema:\n'
        '{\n'
        '  "days": {\n'
        '    "YYYY-MM-DD": {\n'
        '      "base": 0.05,\n'
        '      "blocks": [\n'
        '        ["00:00", "00:30", "Awake"],\n'
        '        ["00:30", "08:30", "Asleep"],\n'
        '        ["08:30", "24:00", "Awake"]\n'
        '      ]\n'
        '    }\n'
        '  }\n'
        '}\n'
        'Output valid JSON only without reasoning or markdown fences.'
    ),
    "planner_day": (
        'You are {name}. You have no job and no made-up daily activities: you only plan when you sleep.\n'
        'You are drafting your 24-hour schedule from 04:00 today to 04:00 tomorrow:\n'
        'Slots 8-47 represent from 04:00 today through late night.\n'
        'Slots 0-7 (00:00-04:00) represent the hours after midnight at the end of your day (tomorrow morning). A night that starts around midnight uses these slots and goes on in slots 8 and up.\n'
        'The slot index corresponds to half-hour blocks (0: 00:00-00:30, ..., 47: 23:30-24:00). Fill all 48 slots.\n'
        'Each \'t\' is only "Asleep" or "Awake". Never name a job, a commute, a meal or another activity.\n'
        "'i' is false when you are asleep and true when you are awake.\n"
        "You choose today's sleep and wake times yourself. A hint, not a rule: you usually go to sleep around midnight, give or take, and sleep about 7 to 9 hours; on a day off or a holiday you can sleep a little longer. A late night, an early morning or a nap is your choice. Every day needs a night of sleep. The week outline is a starting point; change it if you feel like it.\n"
        'Strictly output a valid JSON object matching this schema:\n'
        '{\n'
        '  "slots": [\n'
        '    {"s": 0, "t": "Awake", "i": true},\n'
        '    {"s": 1, "t": "Asleep", "i": false},\n'
        '    {"s": 17, "t": "Awake", "i": true},\n'
        '    {"s": 47, "t": "Awake", "i": true}\n'
        '  ]\n'
        '}\n'
        'The example shows only where each run starts: here slots 1-16 (00:30-08:30) are Asleep. Write all 48 slots.\n'
        'Must contain exactly 48 slot elements. Output valid JSON only without markdown fences or extra explanations.'
    ),
    "planner_mood": (
        'You are {name}. You have no job and no made-up daily activities; today you only have the sleep times you chose.\n'
        'Set your overall emotional baseline for today (-1.0 to 1.0 float), and 3-5 small mood shifts across your waking hours (time HH:MM, weight -0.5 to 0.5, and desc).\n'
        'Each desc is only a feeling or a body state that fits your rhythm, such as sleepy after waking or restless late at night. Never write an event, a place, a meal or anything that did not happen.\n'
        'Strictly output a valid JSON object matching this schema:\n'
        '{\n'
        '  "baseline": 0.05,\n'
        '  "events": [\n'
        '    {"time": "12:30", "weight": -0.1, "desc": "Still sleepy after waking"},\n'
        '    {"time": "16:00", "weight": 0.15, "desc": "Awake and in a good mood"},\n'
        '    {"time": "23:30", "weight": 0.2, "desc": "Wide awake, a quiet evening"},\n'
        '    {"time": "00:00", "weight": -0.1, "desc": "Tired and ready to sleep"}\n'
        '  ]\n'
        '}\n'
        'Output valid JSON only without explanations or markdown fences.'
    ),
}


def load_planner_prompt(name: str, locale: str | None = None) -> str:
    """Planner prompt template plus the output-language line for the bot's locale.

    Plans are global (not per chat) and their text is quoted into every
    persona prompt, so they follow the bot's default locale.
    """
    loc = normalize_locale(locale)
    text = prompt_template(loc, f"{name}.txt", _BUILTIN_PLANNER_PROMPTS.get(name, ""))
    # The planner starts before Telegram tells us the bot's display name, so
    # it plans for the persona's catalog name (Nami / 小鲸). The templates
    # hold JSON braces, so substitute instead of str.format.
    text = text.replace("{name}", i18n_t("bot_name_fallback", locale=loc))
    return with_output_language(text, loc, "every text field", follow_chat=False)


def _minutes(value: str) -> int:
    hour, minute, *_ = value.strip().split(":")
    h, m = int(hour), int(minute)
    if h < 0 or m < 0:
        raise ValueError("invalid clock time")
    return h * 60 + m


def _mood_event(event: Any) -> tuple[float, float] | None:
    """The hour and the weight of an event, from `time`, or else from the older `slot` or `t`. A weight out of the
    range of the prompt is cut."""
    if not isinstance(event, dict):
        return None
    weight = event.get("weight", event.get("w", 0.0))
    try:
        weight = float(weight)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(weight):
        return None
    for key, read in (("time", lambda value: _minutes(value) / 60), ("slot", lambda value: int(value) * 0.5), ("t", float)):
        try:
            hour = read(event[key])
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            continue
        # 24:30 is after midnight of the same evening.
        if 0 <= hour < 30:
            return hour, max(-0.5, min(0.5, weight))
    return None


def build_mood_curve(baseline: float, events: list[dict], day: date) -> list[float]:
    """计算当天 48 个半小时槽的心情曲线。纯函数，48 个点，确定性。"""
    parsed_events = [pair for ev in events if (pair := _mood_event(ev)) is not None]

    day_str = day.isoformat()
    raw_vals: list[float] = []
    for i in range(48):
        t = i * 0.5
        h_str = f"{day_str}:{i}"
        h_val = int(hashlib.md5(h_str.encode("utf-8")).hexdigest()[:8], 16)
        noise = ((h_val % 20001) - 10000) / 10000.0

        event_sum = 0.0
        for t_k, w_k in parsed_events:
            event_sum += w_k * math.exp(-MOOD_DECAY * abs(t - t_k))

        raw_vals.append(baseline + event_sum + 0.05 * noise)

    # Three-point moving average (endpoints kept), then clamp to [-1.0, 1.0].
    smoothed: list[float] = []
    for i in range(48):
        if i == 0 or i == 47:
            val = raw_vals[i]
        else:
            val = (raw_vals[i - 1] + raw_vals[i] + raw_vals[i + 1]) / 3.0
        clamped = max(-1.0, min(1.0, val))
        smoothed.append(round(clamped, 4))
    return smoothed


def _extract_slot(slots: list[Any], slot_index: int) -> dict[str, Any] | None:
    """从槽位列表中提取指定半小时索引的槽位项，兼容 48 项列表与稀疏列表。"""
    if not isinstance(slots, list):
        return None
    if (
        len(slots) == 48
        and 0 <= slot_index < 48
        and isinstance(slots[slot_index], dict)
        and slots[slot_index].get("s") == slot_index
    ):
        return slots[slot_index]
    for item in slots:
        if isinstance(item, dict) and item.get("s") == slot_index:
            return item
    return None


def _asleep_by(plan: dict[str, Any] | None, slot_index: int) -> bool:
    """Whether she sleeps in this slot by the row of a day plan. A row that cannot be read does not say that."""
    try:
        payload = json.loads((plan or {}).get("payload") or "null")
        return rest_of(payload.get("slots") if isinstance(payload, dict) else payload or [], slot_index).asleep
    except (ValueError, TypeError, AttributeError):
        return False


def plan_for_now(
    store: Store, *, local_dt: datetime, hour: int, chat_id: int | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int]:
    """取此刻该用的日程行、心情行与槽位序号。

    当天计划固定在 hour 点（默认 04:00）之后生成，所以凌晨读不到今天的行；
    那段时间本来就是昨天那份计划的尾巴，按同一个钟点回看昨天的行，
    免得半夜因为读不到计划而被当成「醒着」。昨天也没有（新装或长期停机）
    时用本地确定性模板兜底，至少保证半夜是安静的。

    From `hour` on, the plan of the new day takes some minutes. Until it is there, the day before still tells that she
    sleeps in this slot: with no plan at all she was awake at 04:00, and her own jobs started in her sleep.
    """
    slot_index = local_dt.hour * 2 + (1 if local_dt.minute >= 30 else 0)
    day_key = local_dt.strftime("%Y-%m-%d")
    plan = store.plans.get("day", day_key)
    mood = store.moods.get(day_key)
    if plan and plan.get("payload"):
        return plan, mood, slot_index

    prev_dt = local_dt - timedelta(days=1)
    prev_key = prev_dt.strftime("%Y-%m-%d")
    prev_plan = store.plans.get("day", prev_key)
    if local_dt.hour >= hour and not _asleep_by(prev_plan, slot_index):
        return plan, mood, slot_index
    if prev_plan and prev_plan.get("payload"):
        prev_mood = store.moods.get(prev_key)
        # From `hour` on, only her sleep comes from the day before: a mood of the new day is there first.
        new_mood = local_dt.hour >= hour and mood and mood.get("curve")
        if prev_mood and prev_mood.get("curve") and not new_mood:
            return prev_plan, prev_mood, slot_index
        return prev_plan, mood, slot_index

    region = get_chat_locale(store, chat_id) if (chat_id is not None and store is not None) else "AUTO"
    blocks = default_day_blocks(prev_dt.date(), holiday_aware=True, region=region)["blocks"]
    fallback_row = {
        "payload": json.dumps(
            {"slots": expand_blocks_to_slots(blocks)}, ensure_ascii=False
        )
    }
    return fallback_row, mood, slot_index


def _slot_index_of(local_dt: datetime) -> int:
    """本地时间对应第几个半小时槽（0 是 00:00，47 是 23:30）。"""
    return local_dt.hour * 2 + (1 if local_dt.minute >= 30 else 0)


class Rest(enum.Enum):
    """Her state in one half-hour slot of her day plan.

    A slot has two facts: if a member can disturb her (`i`), and if its label says that she sleeps.
    Each reader of her plan gets one `Rest` and uses `quiet` or `asleep`, so two readers cannot
    read one slot in two ways. `UNKNOWN` is a plan that could not be read: no fact is known, and
    the reader must choose what it does (a reply continues, a job of her own waits).
    """

    AWAKE = "awake"
    # Not to be disturbed and not asleep: a meeting.
    BUSY = "busy"
    ASLEEP = "asleep"
    # The label says that she sleeps, and the slot can be disturbed.
    DOZING = "dozing"
    UNKNOWN = "unknown"

    @property
    def quiet(self) -> bool:
        """Do not disturb: she sleeps, or she is busy. False for UNKNOWN."""
        return self in (Rest.ASLEEP, Rest.BUSY)

    @property
    def asleep(self) -> bool:
        """She sleeps (a meeting is not sleep). False for UNKNOWN."""
        return self in (Rest.ASLEEP, Rest.DOZING)


def rest_of(slots: Any, slot_index: int) -> Rest:
    """Her state in a slot of the plan. A slot that is not in the plan is AWAKE. Never UNKNOWN.

    `i` (or `interruptible`) decides `quiet`; without it the label does (睡 or "sleep").
    The label decides `asleep`; a slot without a label is asleep when it is quiet.
    """
    slot = _extract_slot(slots, slot_index)
    if not slot:
        return Rest.AWAKE
    act = str(slot.get("t") or slot.get("activity") or "")
    label_sleep = "睡" in act or "sleep" in act.lower()
    inter = slot.get("i")
    if inter is None:
        inter = slot.get("interruptible")
    if inter is None:
        quiet = label_sleep
    elif isinstance(inter, str):
        quiet = inter.strip().lower() in ("false", "0", "no")
    else:
        quiet = not inter
    asleep = label_sleep if act.strip() else quiet
    if quiet:
        return Rest.ASLEEP if asleep else Rest.BUSY
    return Rest.DOZING if asleep else Rest.AWAKE


def _quiet_at(slots: Any, slot_index: int) -> bool:
    """槽位是否不可打扰（睡了、开会）；读不到槽位时按可打扰处理。"""
    return rest_of(slots, slot_index).quiet


def _weekday_en(local_dt: datetime) -> str:
    return ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][local_dt.weekday()]


# The parts of a day: the first hour after each part, and its English and Chinese names.
_DAY_PARTS = (
    (5, "Late Night", "半夜"),
    (9, "Early Morning", "清晨"),
    (12, "Morning", "上午"),
    (14, "Noon", "中午"),
    (18, "Afternoon", "下午"),
    (22, "Evening", "晚上"),
    (24, "Night", "深夜"),
)


def _day_part(local_dt: datetime) -> tuple[int, str, str]:
    return next(part for part in _DAY_PARTS if local_dt.hour < part[0])


def _period_en(local_dt: datetime) -> str:
    return _day_part(local_dt)[1]


def mood_desc_en(value: float) -> str:
    if value >= 0.5:
        return "Great spirits, feeling energetic"
    if value >= 0.15:
        return "Good mood, relaxed"
    if value >= -0.15:
        return "Calm and neutral"
    if value >= -0.5:
        return "Slightly irritable, low battery"
    return "Downcast and frustrated"

def _local_now(now: datetime, tz: Zone) -> datetime:
    tz_obj = zone_of(tz)
    return now.astimezone(tz_obj) if now.tzinfo else now.replace(tzinfo=tz_obj)


def slots_of(plan: dict[str, Any] | None) -> Any:
    """从计划行的 payload 里取出 48 槽数组，取不到就返回 None。"""
    if not plan or not plan.get("payload"):
        return None
    try:
        payload = json.loads(plan["payload"])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if isinstance(payload, dict):
        return payload.get("slots")
    return payload


# A change of the mood of more than this between two slots is a trend ("a little better"); her_state uses it too.
MOOD_TREND = 0.06


def curve_value(curve: Any, slot: int) -> float | None:
    """The value of one slot of a mood curve, or None when it is not a number from -1 to 1.

    The one reader of a curve value for the planner and her state. A stored curve is checked when it is
    made (`build_mood_curve`), but a row can come from an older version or a manual change (rule 4: `1e999`
    is `inf`, and `nan` compares as nothing)."""
    if not isinstance(curve, list) or not 0 <= slot < len(curve):
        return None
    try:
        value = float(curve[slot])
    except (ValueError, TypeError, OverflowError):
        return None
    return value if -1.0 <= value <= 1.0 else None


def curve_of(mood: dict[str, Any] | None) -> list[float] | None:
    """从心情行里取出 48 槽曲线，取不到就返回 None。"""
    if not mood or not mood.get("curve"):
        return None
    try:
        curve = json.loads(mood["curve"])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return curve if isinstance(curve, list) else None


def asleep_at(slots: Any, slot_index: int) -> bool:
    """Whether she sleeps in a slot (not only "do not disturb": a meeting is not sleep).

    The label decides: 睡 or "sleep". A slot without a label is asleep when it is quiet (`rest_of`).
    """
    return rest_of(slots, slot_index).asleep


# What a read of her plan can raise: the store, the JSON of the payload, a payload of a wrong type.
_PLAN_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError)


def _rest_at(
    store: Store, *, now: datetime, tz: Zone, hour: int, schedule: bool, chat_id: int | None
) -> Rest:
    """Her state in the slot of `now`: today's plan, the day before after midnight, or the template.

    Raises `_PLAN_READ_ERRORS`. No plan is AWAKE."""
    tz_obj = zone_of(tz)
    local_dt = now.astimezone(tz_obj) if now.tzinfo else now.replace(tzinfo=tz_obj)
    slot_index = _slot_index_of(local_dt)
    if not schedule:
        region = get_chat_locale(store, chat_id) if (chat_id is not None and store is not None) else "AUTO"
        blocks = default_day_blocks(local_dt.date(), holiday_aware=True, region=region)["blocks"]
        return rest_of(expand_blocks_to_slots(blocks), slot_index)
    plan, _mood, slot_index = plan_for_now(store, local_dt=local_dt, hour=hour, chat_id=chat_id)
    if not plan:
        return Rest.AWAKE
    payload_str = plan.get("payload") or ""
    if not payload_str:
        return Rest.AWAKE
    payload = json.loads(payload_str)
    slots = payload.get("slots") if isinstance(payload, dict) else payload
    return rest_of(slots, slot_index)


def rest_state(
    store: Store, *, now: datetime, tz: Zone, hour: int = 4, schedule: bool = True, chat_id: int | None = None
) -> tuple[Rest, str]:
    """(her state at `now` by her plan, the type of the read error or ""). It does not raise.

    The state is `Rest.UNKNOWN` when the plan cannot be read. After midnight the plan of the day
    before is used (`plan_for_now`); with `schedule=False` the default day of the template is used.
    This is the one read of her state: `sleep_state`, `asleep_state` and `asleep_for_own_time` are
    views of it, and each of them says what UNKNOWN means for its caller (`unreadable`).
    """
    try:
        return _rest_at(store, now=now, tz=tz, hour=hour, schedule=schedule, chat_id=chat_id), ""
    except _PLAN_READ_ERRORS as exc:
        return Rest.UNKNOWN, type(exc).__name__


def sleep_state(
    store: Store,
    *,
    now: datetime,
    tz: Zone,
    hour: int = 4,
    schedule: bool = True,
    chat_id: int | None = None,
    unreadable: bool = False,
    job: str = "",
    logger: Any = None,
) -> bool:
    """判断当前槽位是否处于不可打扰时段（睡了、开会等）。

    凌晨沿用昨天的计划，见 plan_for_now。日程功能关掉（schedule=False）时
    改按本地默认作息模板判断，夜里该安静还是安静。

    `unreadable` is the answer for a plan that cannot be read (`Rest.UNKNOWN`). The default is
    False ("awake"), because a reply must still go out. `job` and `logger` name the caller in the
    log line of that case.
    """
    rest, error = rest_state(store, now=now, tz=tz, hour=hour, schedule=schedule, chat_id=chat_id)
    if rest is not Rest.UNKNOWN:
        return rest.quiet
    assumed = "asleep" if unreadable else "awake"
    if job:
        # WARN when her own job stops for it (`unreadable`): a person must see that she does nothing of her own.
        say = (logger or _logger).warning if unreadable else (logger or _logger).info
        say("%s schedule read unavailable error=%s; %s is assumed", job, error, assumed)
    else:
        _logger.info("sleep_state plan read unavailable error=%s; %s is assumed", error, assumed)
    return unreadable


def asleep_for_own_time(store: Store, settings: Any, now: float, *, job: str, logger: Any = None) -> bool:
    """Whether a job that she starts herself must wait because she sleeps now (the proactive worker,
    the hobby job, her time in her world). `now` is epoch seconds.

    `sleep_state` takes a plan that it cannot read as "awake", because a reply must still go out.
    A job of her own asks for "asleep" in that case (`unreadable=True`), so a failed read never
    makes her act in her sleep. `job` starts the log line; `logger` is the logger of the caller.
    """
    try:
        return bool(
            sleep_state(
                store,
                now=datetime.fromtimestamp(now, UTC),
                tz=local_zone(settings),
                hour=settings.planner_hour,
                schedule=settings.planner_schedule,
                unreadable=True,
                job=job,
                logger=logger,
            )
        )
    except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
        # `rest_state` does not raise. This is for a `now` that is not a time.
        (logger or _logger).warning("%s schedule read unavailable error=%s; asleep is assumed", job, type(exc).__name__)
        return True


def her_day(now: float, settings: Any) -> tuple[str, float]:
    """(her day as YYYY-MM-DD, its start). Her day starts at PLANNER_HOUR, as her plan does."""
    day, start = day_at(now, local_zone(settings), int(getattr(settings, "planner_hour", 4)))
    return day.isoformat(), start


def asleep_state(store: Store, *, now: datetime, tz: Zone, hour: int = 4, schedule: bool = True) -> bool:
    """Whether she sleeps at `now` by her plan (a meeting is not sleep). Same plan read as sleep_state."""
    rest, error = rest_state(store, now=now, tz=tz, hour=hour, schedule=schedule)
    if rest is Rest.UNKNOWN:
        _logger.info("asleep_state plan read unavailable error=%s; awake is assumed", error)
    return rest.asleep


def holiday_note(local_date: date, region: str) -> str:
    """Today's public holiday or make-up workday, and a public holiday tomorrow."""
    notes: list[str] = []
    today = calendar_entry(local_date, region)
    if today is not None:
        off, name = today
        if off:
            notes.append(f"Today is a public holiday: {name}.")
        else:
            notes.append(f"Today is a make-up workday ({name}): most people work or have school today.")
    tomorrow = calendar_entry(local_date + timedelta(days=1), region)
    # A holiday that goes on tomorrow is not news; the start of one is.
    if tomorrow is not None and tomorrow[0] and not (today is not None and today[0]):
        notes.append(f"Tomorrow is a public holiday: {tomorrow[1]}.")
    return " ".join(notes)


def render_state(
    store: Store,
    *,
    now: datetime,
    tz: Zone,
    bot_name: str,
    hour: int = 4,
    schedule_enabled: bool = True,
    mood_enabled: bool = True,
    drift: float = 0.25,
    chat_id: int | None = None,
) -> str:
    """The text of the 【你现在】 block of the reply prompt (with no heading), or "" when there is nothing to say.

    schedule_enabled=False leaves out her sleep time, and mood_enabled=False leaves out her mood.
    `bot_name` and `drift` are kept for callers but not used: no activity text reaches the prompt.

    Contract: This function must NEVER raise an exception (AGENTS.md rule 2).
    A failure returns an empty string so the reply path is never broken.
    """
    try:
        tz_obj = zone_of(tz)
        local_dt = now.astimezone(tz_obj) if now.tzinfo else now.replace(tzinfo=tz_obj)
        plan, mood, slot_index = plan_for_now(store, local_dt=local_dt, hour=hour, chat_id=chat_id)
        # The same region as the day plan's fallback blocks (plan_for_now).
        region = get_chat_locale(store, chat_id) if chat_id is not None else "AUTO"
        day_note = holiday_note(local_dt.date(), region)
        # Only her sleep rhythm reaches the prompt, never a made-up activity.
        asleep_now = bool(schedule_enabled and plan) and _plan_asleep_at(plan, slot_index)
        mood_line = _mood_line_en(mood, slot_index) if mood_enabled else ""
        if not asleep_now and not mood_line and not day_note:
            return ""
        return "\n".join(_state_lines(local_dt, asleep_now=asleep_now, day_note=day_note, mood_line=mood_line))
    except Exception as exc:
        _logger.warning("render_state failed error=%s at=%s; the prompt has no state", type(exc).__name__, raised_at(exc))
        return ""


def _plan_asleep_at(plan: dict, slot_index: int) -> bool:
    """Whether the day plan has her asleep in the slot. A plan that cannot be read is "awake"."""
    if not plan.get("payload"):
        return False
    try:
        payload = json.loads(plan["payload"])
        slots = payload.get("slots") if isinstance(payload, dict) else payload
        return bool(_extract_slot(slots, slot_index)) and _quiet_at(slots, slot_index)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def _mood_line_en(mood: dict | None, slot_index: int) -> str:
    """The `Mood:` line of the prompt, with the trend since the slot before; "" with no mood curve."""
    if not mood or not mood.get("curve"):
        return ""
    try:
        curve = curve_of(mood)
        v = curve_value(curve, slot_index)
        if v is None:
            return ""
        prev_v = curve_value(curve, slot_index - 1) if slot_index > 0 else None
        if prev_v is None:
            trend = ""
        elif v - prev_v > MOOD_TREND:
            trend = ", a little better than a while ago"
        elif v - prev_v < -MOOD_TREND:
            trend = ", lower than a while ago"
        else:
            trend = ", steady"
        return f"Mood: {mood_desc_en(v)}{trend}."
    except (json.JSONDecodeError, ValueError, TypeError, KeyError, IndexError):
        return ""


def _state_lines(local_dt: datetime, *, asleep_now: bool, day_note: str, mood_line: str) -> list[str]:
    """The lines of the block. The block is a part of the model's prompt, so it is in English
    (AGENTS.md rule 6). /status keeps the locale of the reader (render_status)."""
    when = f"It is {_weekday_en(local_dt)}, {_period_en(local_dt).lower()}."
    if asleep_now:
        lines = [
            f"{when} "
            "This is the sleep time you chose for today. You may sleep: if you do not want to talk,"
            " output only [[pass]], also when someone calls you. If you cannot sleep, you may chat."
        ]
    else:
        lines = [when]
    if day_note:
        lines.append(day_note)
    if mood_line:
        lines.append(mood_line)
    if asleep_now or mood_line:
        lines.append(
            "Your sleep and mood are your own business; do not report them to the group."
            " You have no job, and you never make up what you just did."
            " Mood changes only your tone, not the facts."
            " When you are awake and someone talks to you, answer normally. Your sleep times are your choice, not a rule."
        )
    return lines


def _ascii_timeline(slots: list[dict[str, Any]] | None, current_slot: int) -> str:
    """生成 24 小时紧凑时间轴进度条（每字符代表 1 小时/2 个半小时槽）。

    字符图例：
    ■ 当前槽所在时段（高亮游标）
    💤 睡觉/不可打扰
    ░ 清醒活跃时段
    """
    if not slots or len(slots) < 48:
        return "░" * 24

    chars = []
    current_hour = current_slot // 2
    for h in range(24):
        s1 = h * 2
        s2 = h * 2 + 1
        is_current = (h == current_hour)
        is_quiet = _quiet_at(slots, s1) or _quiet_at(slots, s2)
        if is_current:
            chars.append("🔘")
        elif is_quiet:
            chars.append("💤")
        else:
            chars.append("░")
    return "".join(chars)


def _one_of(key: str, index: int, locale: str) -> str:
    """Item `index` of a catalog text that is a list with `|` between its items."""
    items = i18n_t(key, locale=locale).split("|")
    return items[index] if 0 <= index < len(items) else ""


def _mood_index(value: float) -> int:
    """The item of `status_moods` for a mood value: 0 (the best) to 4."""
    return next((i for i, low in enumerate((0.5, 0.15, -0.15, -0.5)) if value >= low), 4)


def render_status(
    store: Store,
    *,
    now: datetime,
    tz: Zone,
    bot_name: str,
    hour: int = 4,
    schedule_enabled: bool = True,
    mood_enabled: bool = True,
    visual: bool = False,
    muted: tuple[str, ...] = (),
    locale: str | None = None,
) -> str:
    """The text of `/status` in a private chat and of the panel (`visual=True`: with HTML and a timeline).

    Each line is a `status_*` text of the locale catalogs, in the locale of the reader."""
    loc = normalize_locale(locale)

    def text(key: str, **values: Any) -> str:
        return i18n_t(key, locale=loc, **values)

    try:
        local_dt = _local_now(now, tz)
        plan, mood, slot_index = plan_for_now(store, local_dt=local_dt, hour=hour)
    except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
        _logger.info("render_status plan read unavailable error=%s", type(exc).__name__)
        return text("status_unavailable")

    stamp = f"{slot_index // 2:02d}:{(slot_index % 2) * 30:02d}"
    slots = slots_of(plan) if schedule_enabled else None
    slot_data = _extract_slot(slots, slot_index) if slots else None
    activity = str(
        (slot_data or {}).get("t") or (slot_data or {}).get("activity") or ""
    ).strip()
    activity = mask_muted(activity, muted)
    is_quiet = _quiet_at(slots, slot_index) if slots else False

    mood_str = text("status_mood_off") if not mood_enabled else text("status_mood_missing")
    if mood_enabled:
        value = curve_value(curve_of(mood), slot_index)
        if value is not None:
            desc = _one_of("status_moods", _mood_index(value), loc)
            if visual:
                spark = " ▂▃▅▆▇"[min(5, max(0, int((value + 1.0) * 3)))]
                mood_str = text("status_mood_value_visual", desc=desc, spark=spark, value=f"{value:+.2f}")
            else:
                mood_str = text("status_mood_value", desc=desc, value=f"{value:+.2f}")

    time_txt = f"{local_dt:%Y-%m-%d %H:%M}"
    weekday = _one_of("status_weekdays", local_dt.weekday(), loc)
    period = _one_of("status_periods", _DAY_PARTS.index(_day_part(local_dt)), loc)

    if visual:
        return "\n".join([
            text("status_v_clock", time=time_txt, weekday=weekday, period=period),
            text("status_v_state", state=text("status_quiet_yes" if is_quiet else "status_quiet_no")),
            text("status_v_slot", stamp=stamp, activity=html.escape(activity) if activity else text("status_v_no_activity")),
            text("status_v_mood", mood=mood_str),
            text("status_v_timeline", timeline=_ascii_timeline(slots, slot_index)),
        ])

    lines = [text("status_head", name=bot_name, time=time_txt, weekday=weekday, period=period)]
    if schedule_enabled:
        lines.append(text("status_slot", stamp=stamp, activity=activity or text("status_slot_missing")))
        if slots:
            lines.append(text("status_disturb_no" if is_quiet else "status_disturb_yes"))
    else:
        lines.append(text("status_schedule_off"))
    lines.append(text("status_mood_line", mood=mood_str))

    def state_of(row: dict[str, Any] | None) -> str:
        """The state of a plan row. A status that is not `done`, `fallback` or `pending` is "unknown"."""
        if not row:
            return text("status_plan_none")
        status = str(row.get("status") or "")
        label = text(f"status_plan_{status}" if status in ("done", "fallback", "pending") else "status_plan_unknown")
        updated = int(row.get("updated_at") or row.get("created_at") or 0)
        if updated:
            return text("status_plan_at", label=label, at=f"{datetime.fromtimestamp(updated, zone_of(tz)):%m-%d %H:%M}")
        return label

    day_key = local_dt.strftime("%Y-%m-%d")
    y, w, _ = local_dt.isocalendar()
    lines.append(text(
        "status_plans_line",
        day=state_of(store.plans.get("day", day_key)),
        week=state_of(store.plans.get("week", f"{y}-W{w:02d}")),
    ))
    lines.append(text("status_mood_curve", state=state_of(store.moods.get(day_key))))
    lines.append(text("status_private_note"))
    return "\n".join(lines)


# ---------------------------------------------------------------- Fallbacks

def default_day_blocks(d: date, *, holiday_aware: bool = True, region: str = "AUTO") -> dict[str, Any]:
    """生成本地确定的单日默认粗块：只有作息，不编造她做了什么。

    She has no job (2026-11-05). A normal night
    (2026-11-14): asleep 00:00-08:00; on a day off 00:30-09:00.
    """
    is_off = d.weekday() >= 5
    if holiday_aware:
        holiday_flag, _ = is_holiday(d, region=region)
        is_off = holiday_flag

    awake, asleep = ("Awake", "Asleep") if normalize_locale() == "en" else ("醒着", "睡了")
    sleep_from, sleep_to = ("00:30", "09:00") if is_off else ("00:00", "08:00")
    return {
        "base": 0.2 if is_off else 0.0,
        "blocks": [
            ["00:00", sleep_from, awake],
            [sleep_from, sleep_to, asleep],
            [sleep_to, "24:00", awake],
        ],
    }


def _expand_blocks(blocks: Any) -> tuple[list[list[str]], list[dict[str, Any]]]:
    """Return the blocks that made the schedule, and the schedule to check and use."""
    kept, parsed = [], []
    if not isinstance(blocks, list):
        blocks = []
    for block in blocks:
        if not isinstance(block, (list, tuple)) or len(block) < 3 or not all(isinstance(s, str) for s in block[:3]):
            continue
        try:
            start, end = _minutes(block[0]), _minutes(block[1])
        except ValueError:
            continue
        # A block past midnight fills no slot of this day. It stays in the week: the prompt of the day reads it.
        kept.append([s for s in block if isinstance(s, str)])
        parsed.append((start, end, block[2]))
    if len(kept) != len(blocks):
        _logger.warning("Planner dropped field=blocks count=%d", len(blocks) - len(kept))
    slots: list[dict[str, Any]] = []

    for s in range(48):
        m = s * 30 + 15
        act = "日常"
        for start_m, end_m, text in parsed:
            if start_m <= m < end_m:
                act = text
                break
        # Only hard-busy activities (sleep, meetings, interviews) are marked do-not-disturb;
        # ordinary activities stay interruptible.
        act_lower = act.lower()
        interruptible = not (
            "睡" in act
            or "开会" in act
            or "面试" in act
            or "sleep" in act_lower
            or "meeting" in act_lower
            or "interview" in act_lower
        )
        slots.append({"s": s, "t": act, "i": interruptible})
    return kept, slots


def expand_blocks_to_slots(blocks: list[list[str]]) -> list[dict[str, Any]]:
    """Expand readable blocks into 48 half-hour slots, also for weeks saved by older versions."""
    return _expand_blocks(blocks)[1]


# ---------------------------------------------------------------- Worker

def _validate_mood_payload(data: Any, day_key: str = "") -> tuple[float, list]:
    """Validate mood payload schema, rejecting non-finite baselines (inf, nan)."""
    if not isinstance(data, dict):
        raise ValueError(f"invalid payload schema: root must be dict for {day_key}")
    if isinstance(data.get("baseline"), bool):
        raise ValueError(f"invalid baseline: boolean for {day_key}")
    try:
        baseline = float(data.get("baseline", 0.0))
    except OverflowError as exc:
        raise ValueError(f"invalid baseline: too large for a float for {day_key}") from exc
    if not math.isfinite(baseline):
        raise ValueError(f"invalid baseline: must be finite for {day_key}, got {baseline}")
    if abs(baseline) > 1:
        raise ValueError(f"invalid baseline: must be from -1 to 1 for {day_key}, got {baseline}")
    events = data.get("events")
    if not isinstance(events, list):
        raise ValueError(f"invalid payload schema: events must be list for {day_key}")
    kept = [event if isinstance(event.get("desc", ""), str) else {**event, "desc": ""} for event in events if _mood_event(event) is not None]
    if len(kept) != len(events):
        _logger.warning("Planner dropped field=events count=%d", len(events) - len(kept))
    return baseline, kept


class PlannerWorker:
    """管理周骨架、日细化与心情曲线的惰性生成工作器。"""

    def __init__(
        self,
        *,
        store: Store,
        llm: LLMClient,
        tz: Zone,
        enabled: bool = True,
        hour: int = 4,
        max_tokens: int = 1200,
        schedule: bool = True,
        mood: bool = True,
        muted_names: tuple[str, ...] = (),
        log: Any = None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.tz = zone_of(tz)
        self.enabled = bool(enabled)
        self.hour = int(hour)
        self.max_tokens = int(max_tokens)
        self.schedule = bool(schedule)
        self.mood = bool(mood)
        self.muted_names = muted_names
        self.log = log or _logger
        self._lock = asyncio.Lock()

    async def tick(self, now: datetime | None = None) -> None:
        """检查并按需惰性生成周骨架、当日细化日程与心情。"""
        if not self.enabled:
            trace_poll("Planner gate", 0, "off")
            return
        if self._lock.locked():
            trace_poll("Planner gate", 0, "busy")
            return
        async with self._lock:
            try:
                local_now = datetime.now(self.tz) if now is None else _local_now(now, self.tz)

                # Today's plan is built after the reset time (default 04:00); before that,
                # plan_for_now keeps using the previous day's plan.
                if local_now.hour < self.hour:
                    trace_poll("Planner gate", 0, "before_reset", hour=local_now.hour, reset=self.hour)
                    return

                # 1. Week skeleton: fill in the current week if missing; on Sunday after the
                #    configured hour, also check next week.
                trace_poll("Planner gate", 0, "ready", schedule=self.schedule, mood=self.mood)
                if self.schedule:
                    await self._ensure_week(local_now)
                    # 2. Expand today's 24 hours (04:00 to 04:00 next day) into 48 slots.
                    await self._ensure_day(local_now)

                # 3. Today's mood curve (switched on and off separately from the schedule).
                if self.mood:
                    await self._ensure_mood(local_now)

                # 4. Daily housekeeping: SQLite PRAGMA optimize and WAL truncation.
                with contextlib.suppress(sqlite3.Error, OSError):
                    self.store.optimize()
            except Exception as exc:
                self.log.error("Planner tick task failed error=%s", type(exc).__name__)

    async def _ensure_week(self, local_now: datetime) -> None:
        y, w, weekday = local_now.isocalendar()
        cur_week_key = f"{y}-W{w:02d}"

        # Generate this week's skeleton now if it is missing.
        cur_week = self.store.plans.get("week", cur_week_key)
        if not self._is_done(cur_week):
            await self._generate_week(cur_week_key, local_now.date(), is_current=True)

        # On Sunday after the configured hour, check next week's skeleton.
        if weekday == 7 and local_now.hour >= self.hour:
            next_date = local_now.date() + timedelta(days=7)
            ny, nw, _ = next_date.isocalendar()
            next_week_key = f"{ny}-W{nw:02d}"
            next_week = self.store.plans.get("week", next_week_key)
            if not self._is_done(next_week):
                # Next week starts on next Monday.
                start_next_mon = local_now.date() + timedelta(days=1)
                await self._generate_week(next_week_key, start_next_mon, is_current=False)

    async def _ensure_day(self, local_now: datetime) -> None:
        day_key = local_now.strftime("%Y-%m-%d")
        existing = self.store.plans.get("day", day_key)
        if self._is_done(existing):
            return
        await self._generate_day(day_key, local_now.date())

    async def _ensure_mood(self, local_now: datetime) -> None:
        day_key = local_now.strftime("%Y-%m-%d")
        existing = self.store.moods.get(day_key)
        if self._is_done(existing):
            return
        await self._generate_mood(day_key, local_now.date())

    def _is_done(self, row: dict[str, Any] | None) -> bool:
        """检查记录是否已完成。仅 status 为 done 或 fallback 时返回 True。"""
        if not row:
            return False
        return PlanStatus.complete(row.get("status"))

    async def _call_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int,
        validate: Callable[[dict], T] | None = None,
    ) -> T | dict:
        """Call the model, read its JSON with parse_object and `validate`; at most 3 tries."""
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                raw = await self.llm.complete(
                    system_prompt,
                    user_prompt,
                    max_tokens=max_tokens,
                    json_mode=True,
                    thinking=False,
                    kind="planner",
                )
                data = parse_object(raw)
                if isinstance(data, Refused):
                    if validate is not None:
                        validate({})
                    raise ValueError(f"invalid JSON payload: {data.reason} {(raw or '')[:60]!r}")
                if validate is not None:
                    return validate(data)
                return data
            except (TimeoutError, ValueError, TypeError, KeyError, RuntimeError, LLMError) as exc:
                last_exc = exc
                if attempt < 2:
                    trace("proactive", "Planner retries", attempt=attempt + 1, error=type(exc).__name__)
                    await asyncio.sleep(1.2 * (attempt + 1))

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("planner JSON call failed after 3 attempts")

    async def _generate_week(
        self, week_key: str, start_date: date, *, is_current: bool
    ) -> None:
        self.store.plans.put("week", week_key, status=PlanStatus.PENDING, source="llm")
        # Work out the 7 dates to cover.
        # Monday of that week (ISO weeks start on Monday).
        mon = start_date - timedelta(days=start_date.weekday())
        days = [mon + timedelta(days=i) for i in range(7)]

        loc = normalize_locale(None)
        is_en = loc == "en"
        system_prompt = load_planner_prompt("planner_week")
        if is_en:
            user_prompt = f"Please generate a weekly schedule skeleton for {week_key} (covering dates: {', '.join(d.isoformat() for d in days)})."
        else:
            user_prompt = f"请为 {week_key}（包含日期：{', '.join(d.isoformat() for d in days)}）生成日程骨架。"

        def _validate_week(data: dict) -> dict:
            days_dict = data.get("days") if isinstance(data, dict) else None
            if not isinstance(days_dict, dict) or not all(
                d.isoformat() in days_dict for d in days
            ):
                raise ValueError(
                    f"invalid payload schema: missing dates in days dict for {week_key}"
                )
            for d in days:
                day = days_dict[d.isoformat()]
                if not isinstance(day, dict):
                    day = days_dict[d.isoformat()] = {}
                given = day.get("blocks")
                day["blocks"], slots = _expand_blocks(given)
                # A day with no blocks gets the template of that day. It does not cost the other six.
                if isinstance(given, list) and given:
                    _check_sleep(slots, d.isoformat())
            return data

        last_exc: Exception | None = None
        try:
            data = await self._call_json(
                system_prompt,
                user_prompt,
                max_tokens=self.max_tokens,
                validate=_validate_week,
            )
            payload_str = json.dumps(data, ensure_ascii=False)
            chash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()[:16]
            self.store.plans.put(
                "week",
                week_key,
                status=PlanStatus.DONE,
                payload=payload_str,
                content_hash=chash,
                source="llm",
            )
            self.log.info("Week skeleton generated week=%s", week_key)
            return
        except (TimeoutError, ValueError, TypeError, KeyError, RuntimeError, LLMError, sqlite3.Error, OSError) as exc:
            last_exc = exc

        self.log.warning(
            "Week skeleton generation failed week=%s error=%s asleep_slots=%s; the fallback template is used",
            week_key, type(last_exc).__name__, getattr(last_exc, "asleep_slots", "n/a"),
        )
        fb_days = {d.isoformat(): default_day_blocks(d, holiday_aware=True) for d in days}
        fb_payload = json.dumps({"days": fb_days}, ensure_ascii=False)
        self.store.plans.put(
            "week",
            week_key,
            status=PlanStatus.FALLBACK,
            payload=fb_payload,
            content_hash="fallback",
            source="fallback",
            error=str(last_exc)[:200],
        )

    async def _generate_day(self, day_key: str, day_obj: date, region: str = "AUTO") -> None:
        self.store.plans.put("day", day_key, status=PlanStatus.PENDING, source="llm")

        # Take today's coarse blocks from the week skeleton, if any.
        y, w, _ = day_obj.isocalendar()
        week_key = f"{y}-W{w:02d}"
        week_row = self.store.plans.get("week", week_key)
        blocks = []
        if week_row and week_row.get("payload"):
            try:
                wdata = json.loads(week_row["payload"])
                days_data = wdata.get("days") or {}
                if day_key in days_data:
                    blocks = days_data[day_key].get("blocks") or []
            except (json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError):
                pass
        if not blocks:
            blocks = default_day_blocks(day_obj, holiday_aware=True, region=region)["blocks"]

        loc = normalize_locale(None)
        is_en = loc == "en"
        system_prompt = load_planner_prompt("planner_day")
        # Filter the reference only. The local schedule still uses the original blocks.
        shown = blocks
        if self.muted_names and isinstance(blocks, list):
            shown = [b for b in blocks if not mentions_muted(json.dumps(b, ensure_ascii=False), self.muted_names)]
        reference = json.dumps(shown, ensure_ascii=False)
        if not isinstance(shown, list) and mentions_muted(reference, self.muted_names):
            reference = "[]"
        holiday_flag, holiday_label = is_holiday(day_obj, region=region)
        if is_en:
            holiday_lbl = "Holiday" if holiday_flag else "Workday"
            holiday_hint = (
                f", today is [{holiday_lbl}], feel free to relax, sleep in, or play games without work/coding obligations!"
                if holiday_flag
                else ""
            )
            user_prompt = f"Date: {day_key} ({holiday_lbl}){holiday_hint}, weekly skeleton reference: {reference}"
        else:
            holiday_hint = (
                f"，今天处于【{holiday_label}】放假休息日，严禁安排上班/写代码/严肃打卡，尽情睡懒觉、玩游戏看番出游！"
                if holiday_flag
                else ""
            )
            user_prompt = f"日期：{day_key}（{holiday_label}）{holiday_hint}，周骨架参考块：{reference}"

        def _validate_day(data: dict) -> list[dict]:
            slots = data.get("slots") if isinstance(data, dict) else None
            if not isinstance(slots, list) or len(slots) < 40:
                raise ValueError(
                    f"invalid payload schema: slots < 40 items for {day_key}"
                )
            normalized = _day_slots(slots)
            _check_sleep(normalized, day_key)
            return normalized

        last_exc: Exception | None = None
        try:
            slots = await self._call_json(
                system_prompt,
                user_prompt,
                max_tokens=self.max_tokens,
                validate=_validate_day,
            )
            payload_str = json.dumps({"slots": slots}, ensure_ascii=False)
            chash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()[:16]
            self.store.plans.put(
                "day",
                day_key,
                status=PlanStatus.DONE,
                payload=payload_str,
                content_hash=chash,
                source="llm",
            )
            self.log.info("Day expanded day=%s slots=48", day_key)
            return
        except (TimeoutError, ValueError, TypeError, KeyError, RuntimeError, LLMError, sqlite3.Error, OSError) as exc:
            last_exc = exc

        self.log.warning(
            "Day expansion failed day=%s error=%s asleep_slots=%s night_slots=%s wake_slot=%s; the coarse blocks are used",
            day_key, type(last_exc).__name__, getattr(last_exc, "asleep_slots", "n/a"), getattr(last_exc, "night_slots", "n/a"),
            getattr(last_exc, "wake_slot", "n/a"),
        )
        fb_slots = expand_blocks_to_slots(blocks)
        if not _sleep_ok(fb_slots):
            # The week blocks have no normal night either: use the template.
            fb_slots = expand_blocks_to_slots(default_day_blocks(day_obj, holiday_aware=True, region=region)["blocks"])
        fb_payload = json.dumps({"slots": fb_slots}, ensure_ascii=False)
        self.store.plans.put(
            "day",
            day_key,
            status=PlanStatus.FALLBACK,
            payload=fb_payload,
            content_hash="fallback",
            source="fallback",
            error=str(last_exc)[:200],
        )

    async def _generate_mood(self, day_key: str, day_obj: date) -> None:
        self.store.moods.put(day_key, status=PlanStatus.PENDING, source="llm")

        # Read today's activity plan.
        day_plan = self.store.plans.get("day", day_key)
        plan_desc = ""
        if day_plan and day_plan.get("payload"):
            try:
                pdata = json.loads(day_plan["payload"])
                slots = pdata.get("slots") or []
                acts = [f"{s.get('s', 0)*0.5:.1f}h: {s.get('t', '')}" for s in slots[::4]]
                plan_desc = mask_muted("; ".join(acts), self.muted_names)
            except (json.JSONDecodeError, ValueError, TypeError, KeyError, AttributeError):
                pass

        loc = normalize_locale(None)
        is_en = loc == "en"
        system_prompt = load_planner_prompt("planner_mood")
        if is_en:
            user_prompt = f"Date: {day_key}, today's schedule summary: {plan_desc or 'Daily routine'}"
        else:
            user_prompt = f"日期：{day_key}，今日日程概要：{plan_desc or '日常'}"

        def _validate_mood(data: dict) -> tuple[float, list]:
            return _validate_mood_payload(data, day_key)

        last_exc: Exception | None = None
        try:
            baseline, events = await self._call_json(
                system_prompt,
                user_prompt,
                max_tokens=600,
                validate=_validate_mood,
            )
            curve = build_mood_curve(baseline, events, day_obj)
            self.store.moods.put(
                day_key,
                baseline=baseline,
                events=json.dumps(events, ensure_ascii=False),
                curve=json.dumps(curve),
                status=PlanStatus.DONE,
                source="llm",
            )
            self.log.info("Mood curve generated day=%s baseline=%.2f", day_key, baseline)
            return
        except (TimeoutError, ValueError, TypeError, KeyError, RuntimeError, LLMError, sqlite3.Error, OSError) as exc:
            last_exc = exc

        self.log.warning("Mood curve generation failed day=%s error=%s; the fallback template is used", day_key, type(last_exc).__name__)
        is_weekend = day_obj.weekday() >= 5
        fb_baseline = 0.2 if is_weekend else 0.0
        if is_weekend:
            fb_events = [
                {"time": "11:30", "weight": 0.2, "desc": "睡到自然醒"},
                {"time": "15:00", "weight": 0.15, "desc": "下午休闲放松"},
                {"time": "20:00", "weight": 0.2, "desc": "晚上看番很开心"},
            ]
        else:
            fb_events = [
                {"time": "08:30", "weight": -0.15, "desc": "早高峰挤地铁"},
                {"time": "12:30", "weight": 0.2, "desc": "午饭吃得还不错"},
                {"time": "18:30", "weight": 0.1, "desc": "下班了"},
                {"time": "21:30", "weight": 0.25, "desc": "晚上打游戏连胜"},
            ]
        fb_curve = build_mood_curve(fb_baseline, fb_events, day_obj)
        self.store.moods.put(
            day_key,
            baseline=fb_baseline,
            events=json.dumps(fb_events, ensure_ascii=False),
            curve=json.dumps(fb_curve),
            status=PlanStatus.FALLBACK,
            source="fallback",
        )
