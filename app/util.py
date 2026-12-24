"""Small shared helpers: time, parsing."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def today(tz_name: str = "America/Toronto") -> date:
    """Today's date in the business's timezone, not the server's."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:  # tz database missing: fall back to the machine's date
        return date.today()


def parse_date(text: str | None) -> date | None:
    """Parse YYYY-MM-DD. Empty gives None; anything else invalid raises ValueError."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"'{text}' is not a valid date.") from None


MAX_ID = 2**63 - 1  # the largest whole number the database can hold


def to_int(text: str | None) -> int | None:
    """A whole number from a form or an address, or None. A number too large for the
    database to hold is None as well: nothing could be stored under it."""
    try:
        value = int((text or "").strip())
    except ValueError:
        return None
    return value if -MAX_ID <= value <= MAX_ID else None


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())
