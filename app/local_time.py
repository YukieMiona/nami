"""Local clock inputs shared by settings, budget dates and the world engine."""

from datetime import timedelta, timezone

# The bot passes its time zone. Simulations can supply an offset in hours.
Zone = timezone | float


def zone_of(zone: Zone) -> timezone:
    """Use the supplied clock, or make a fixed zone for a numeric offset."""
    return zone if isinstance(zone, timezone) else timezone(timedelta(hours=float(zone)))
