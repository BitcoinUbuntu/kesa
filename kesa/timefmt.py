"""Times as people read them: in this computer's local time zone.

Files keep UTC (the results CSV, the notes written into it, payout ids); only
what is shown on screen - and the {date} a memo is filled with - is local.

One format everywhere: '26 Nov 2026, 14:35'. A date on its own carries its
zone (``stamp``); a column of dates says the zone once, in its header
(``day_time``).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional


def local(when: datetime) -> datetime:
    """``when`` in local time (a naive datetime is taken as UTC). A date the OS
    can't convert (Windows refuses years before 1970 or after 3000, as a
    hand-edited results file might hold) stays in UTC: shown, never raised -
    this runs inside the runner's report write."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    try:
        return when.astimezone()
    except (OSError, OverflowError, ValueError):
        return when.astimezone(timezone.utc)


def zone(when: Optional[datetime] = None) -> str:
    """The local zone as an offset: 'UTC+2', 'UTC-5:30', or 'UTC'."""
    off = local(when or datetime.now(timezone.utc)).utcoffset() or timedelta(0)
    mins = int(off.total_seconds() // 60)
    if mins == 0:
        return "UTC"
    hours, rest = divmod(abs(mins), 60)
    return f"UTC{'+' if mins > 0 else '-'}{hours}" + (f":{rest:02d}" if rest else "")


def day_time(when: datetime) -> str:
    """'26 Nov 2026, 14:35' (the zone said elsewhere, e.g. a column header)."""
    w = local(when)
    return f"{w.day} {w:%b %Y}, {w:%H:%M}"


def stamp(when: datetime) -> str:
    """'26 Nov 2026, 14:35 (UTC+2)' - a date and time on its own, with its zone."""
    return f"{day_time(when)} ({zone(when)})"


def hhmm(when: datetime) -> str:
    """'14:35'."""
    return f"{local(when):%H:%M}"


def today() -> date:
    """Today's local date (a memo's {date})."""
    return datetime.now().astimezone().date()
