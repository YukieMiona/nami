"""Local clock inputs shared by settings, budget dates and the world engine."""

import math
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The bot passes its time zone. Simulations can supply an offset in hours.
Zone = tzinfo | float


def zone_of(zone: Zone) -> tzinfo:
    """Use the supplied clock, or make a fixed zone for a numeric offset."""
    return zone if isinstance(zone, tzinfo) else timezone(timedelta(hours=float(zone)))


def named_zone(name: str) -> ZoneInfo | None:
    """Only zone keys, never a path or the host's local clock. Use the same check at each input."""
    if not isinstance(name, str) or not name or len(name) > 255 or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", name):
        return None
    if name in ("localtime", "posixrules") or name.startswith(("posix/", "right/")):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def wall_times(local: datetime) -> tuple[float, ...]:
    """Instants of a local clock reading, earliest first. A missing time means the end of the gap."""
    first = local.replace(fold=0).timestamp()
    if isinstance(local.tzinfo, timezone):
        return (first,)
    second = local.replace(fold=1).timestamp()
    if first <= second:
        return (first,) if first == second else (first, second)
    # In a gap the two offsets put the time on opposite sides of the jump, in reverse order.
    # Find the transition second itself: 02:30 in a gap from 02:00 to 03:00 means 03:00.
    low, high = math.floor(second), math.ceil(first)
    while high - low > 1:
        middle = (low + high) // 2
        if datetime.fromtimestamp(middle, local.tzinfo) < local:
            low = middle
        else:
            high = middle
    return (float(high),)


def start_on(day: date, zone: tzinfo, hour: int = 0) -> float:
    """The first occurrence of a day boundary on this date."""
    return wall_times(datetime(day.year, day.month, day.day, hour, tzinfo=zone))[0]


def day_at(now: float, zone: tzinfo, hour: int = 0) -> tuple[date, float]:
    """The date and start of the local day containing this instant."""
    day = datetime.fromtimestamp(now, zone).date()
    start = start_on(day, zone, hour)
    if now < start:
        day -= timedelta(days=1)
        start = start_on(day, zone, hour)
    return day, start
