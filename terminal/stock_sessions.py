"""Scheduled regular-session boundaries for supported global equity exchanges."""

import logging
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from operator import itemgetter

import exchange_calendars as calendars
from exchange_calendars.errors import NoSessionsError

log = logging.getLogger("roundline")
NON_EQUITY = {"24/5", "24/7", "CMES", "XCBF", "XEUR", "us_futures"}
EQUITY_EXCHANGES = tuple(
    name for name in calendars.get_calendar_names(include_aliases=False) if name not in NON_EQUITY
)


def following_month(day):
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


@lru_cache(maxsize=4)
def session_events(year, month):
    month_start = datetime(year, month, 1, tzinfo=UTC).date()
    next_month = following_month(month_start)
    # Allow for exchanges whose local trading date differs from the UTC date.
    first = month_start - timedelta(days=2)
    last = next_month + timedelta(days=2)
    events = []
    for exchange in EQUITY_EXCHANGES:
        # Some venues publish holiday data only through the end of a specific year.
        for calendar_year in range(first.year, last.year + 1):
            start = max(first, date(calendar_year, 1, 1)).isoformat()
            end = min(last, date(calendar_year, 12, 31)).isoformat()
            try:
                schedule = calendars.get_calendar(exchange, start=start, end=end).schedule
            except NoSessionsError:
                continue
            except ValueError as exc:
                log.warning("Stock session calendar %s unavailable for %s to %s: %s", exchange, start, end, exc)
                continue
            for phase in ("open", "close"):
                events.extend((int(stamp.timestamp()), exchange, phase) for stamp in schedule[phase])
    return tuple(sorted(events))


# Late Trend uses the full calendar for its historical comparison feature.
PAUSE_EXCHANGES = frozenset({"XNYS", "XTKS", "XLON"})
PAUSE_LEAD = 15 * 60
PAUSE_AFTER = {"open": 30 * 60, "close": 15 * 60}


@lru_cache(maxsize=4)
def pause_events(year, month):
    return tuple(event for event in session_events(year, month) if event[1] in PAUSE_EXCHANGES)


def adjacent_events(now, *, pause_only=False):
    date = datetime.fromtimestamp(now, tz=UTC)
    events = (pause_events if pause_only else session_events)(date.year, date.month)
    index = bisect_right(events, now, key=itemgetter(0))
    previous = events[index - 1] if index else None
    upcoming = events[index] if index < len(events) else None
    return previous, upcoming


def warm_next_month(now):
    month = following_month(datetime.fromtimestamp(now, tz=UTC).date())
    session_events(month.year, month.month)
