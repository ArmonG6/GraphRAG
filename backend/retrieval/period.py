"""A time limit as retrieval uses it: `since` (included) up to `until` (not included).

Both are calendar dates (from app/llm/time_window.py) or None for no bound. Dates in the
graph are datetimes in UTC, so a date stands for midnight UTC at its start: "until
2023-01-01" keeps everything before the first moment of 2023.
"""

from datetime import date, datetime, time, timezone


def start_of(day: date | None) -> datetime | None:
    """Midnight UTC at the start of `day`, the way Neo4j stores dates; None stays None."""
    return datetime.combine(day, time.min, tzinfo=timezone.utc) if day else None


def within(at: datetime, since: date | None, until: date | None) -> bool:
    """Whether `at` is on or after `since` and before `until` (either may be None)."""
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return (since is None or at >= start_of(since)) and (until is None or at < start_of(until))
