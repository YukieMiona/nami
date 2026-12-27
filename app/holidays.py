"""Statutory holidays and make-up workday calendar engine.

Supports China statutory holidays (CN) and multi-region extension, allowing
the schedule planner to adapt daily activity schedules to relaxed holiday pacing.
"""
from __future__ import annotations

import functools
import json
import logging
import os
from datetime import date
from pathlib import Path

from .i18n import DEFAULT_LOCALE, normalize_locale

try:
    import holidays as _pkg
except ImportError:
    _pkg = None

log = logging.getLogger(__name__)
if _pkg is None:
    log.warning("Python package holidays is absent; the calendar uses the JSON files only")

# Data directory discovery: prioritize app/data/holidays, then repo data/holidays
_DATA_DIR = Path(__file__).parent / "data" / "holidays"
if not _DATA_DIR.is_dir():
    _DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "holidays"

_WEEKEND_LABELS: dict[str, tuple[str, str]] = {
    "zh": ("周末休息日", "工作日"),
    "zh-tw": ("週末休息日", "工作日"),
    "ja": ("週末休日", "平日"),
    "en": ("Weekend", "Workday"),
}


def _normalize_region(region: str | None) -> str:
    """Normalize input locale or region identifier to standard calendar code."""
    raw = (region or "zh").strip().lower().replace("_", "-")
    if raw == "auto":
        # Her own day has no chat: the language of the bot decides, also inside the handler of a chat with another language.
        raw = normalize_locale(os.environ.get("BOT_LOCALE") or DEFAULT_LOCALE)
    if raw in ("zh", "zh-cn", "zh-hans", "cn", ""):
        return "zh"
    if raw in ("zh-tw", "zh-hk", "zh-hant", "tw", "hk"):
        return "zh-tw"
    if raw in ("ja", "ja-jp", "jp"):
        return "ja"
    if raw.startswith("en") or raw in ("us", "uk"):
        return "en"
    return "zh"


# Package country code and language for each calendar region.
_PKG_SOURCE: dict[str, tuple[str, str]] = {
    "zh": ("CN", "zh_CN"),
    "zh-tw": ("TW", "zh_TW"),
    "ja": ("JP", "ja"),
    "en": ("US", "en_US"),
}

# Mark for a holiday that falls on a weekend: the day is a day off already.
_WEEKEND_HOLIDAY_MARK: dict[str, str] = {
    "zh": "（周末，本来就休息）",
    "zh-tw": "（週末，本來就休息）",
    "ja": "（週末のため元々休み）",
    "en": " (a weekend day off already)",
}

_SWAPPED_WORKDAY_LABEL: dict[str, str] = {
    "zh": "调休上班",
    "zh-tw": "補班",
    "ja": "振替出勤",
    "en": "Make-up workday",
}


def _package_calendar(region: str, year: int) -> dict[tuple[int, int], tuple[bool, str]]:
    """The calendar of the `holidays` package for one region and year; empty without the package.

    `_load_calendar_data` caches the result.
    """
    if _pkg is None:
        return {}
    country, language = _PKG_SOURCE.get(region, _PKG_SOURCE["zh"])
    source = _pkg.country_holidays(country, years=year, language=language)
    mark = _WEEKEND_HOLIDAY_MARK.get(region, "")
    mapping: dict[tuple[int, int], tuple[bool, str]] = {}
    for day, name in source.items():
        if day.year != year:
            continue
        label = f"{name}{mark}" if day.weekday() >= 5 else str(name)
        mapping[(day.month, day.day)] = (True, label)
    # Swapped working days (the mainland); other sources have none.
    for day in getattr(source, "weekend_workdays", ()):
        if day.year == year:
            mapping[(day.month, day.day)] = (False, _SWAPPED_WORKDAY_LABEL.get(region, "Workday"))
    return mapping


@functools.lru_cache(maxsize=32)
def _load_calendar_data(region: str, year: int) -> dict[tuple[int, int], tuple[bool, str]]:
    """Load and cache statutory holiday and workday shifts for a specific region and year.

    The `holidays` package is the base; a date in the JSON file wins over the package.
    A missing or broken file leaves the package calendar (or a weekend-only calendar
    without the package) and logs one warning.
    """
    base = dict(_package_calendar(region, year))
    file_name = f"{region}_{year}.json"
    file_path = _DATA_DIR / file_name

    if not file_path.is_file():
        if not base:
            log.warning(
                "Holiday data file missing for region=%s year=%d (%s); falling back to weekend calendar",
                region, year, file_path,
            )
        return base

    try:
        content = file_path.read_text(encoding="utf-8")
        data = json.loads(content)
        if not isinstance(data, dict):
            raise ValueError("calendar is not a JSON object")
        mapping = dict(base)
        for section, off in (("holidays", True), ("workdays", False)):
            entries = data.get(section, {})
            if not isinstance(entries, dict):
                raise ValueError(f"{section} is not a JSON object")
            for d_str, label in entries.items():
                day = date.fromisoformat(str(d_str))
                if day.year != year:
                    raise ValueError(f"{d_str} is not in {year}")
                mapping[(day.month, day.day)] = (off, str(label))
        return mapping
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning(
            "Holiday data file broken for region=%s year=%d (%s): %s; falling back to base calendar",
            region, year, file_path, exc,
        )
        return base


def calendar_entry(d: date, region: str = "AUTO") -> tuple[bool, str] | None:
    """The official calendar row for d, or None for a normal day.

    (True, name) is a public holiday; (False, name) is a make-up workday.
    """
    return _load_calendar_data(_normalize_region(region), d.year).get((d.month, d.day))


def is_holiday(d: date, region: str = "AUTO") -> tuple[bool, str]:
    """Determine whether the specified date is a statutory rest day or workday.

    Returns: (is_holiday: bool, label: str)
    - Statutory holiday returns (True, label)
    - Make-up working day (even on weekends) returns (False, label)
    - Regular weekend returns (True, weekend_label)
    - Regular weekday returns (False, workday_label)
    """
    norm_region = _normalize_region(region)
    calendar = _load_calendar_data(norm_region, d.year)
    key = (d.month, d.day)

    if key in calendar:
        return calendar[key]

    weekend_label, workday_label = _WEEKEND_LABELS.get(norm_region, _WEEKEND_LABELS["zh"])
    is_weekend = d.weekday() >= 5
    if is_weekend:
        return True, weekend_label
    return False, workday_label
