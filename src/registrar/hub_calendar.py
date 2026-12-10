"""Sessions for the Hub: the trading calendar is the set of dates on which the owner's calendar symbol (setting `calendar_symbol`)
has a bar, read through the injectable PriceSource (the same one tracking uses). Regular session = 09:30 to 16:00 America/New_York.
No holiday table is shipped: a session is a date with a bar, so a missing bar of the calendar symbol is invisible (documented)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)


def session_open(d: date) -> datetime:
    return datetime.combine(d, OPEN, tzinfo=NY).astimezone(timezone.utc)


def session_close(d: date) -> datetime:
    return datetime.combine(d, CLOSE, tzinfo=NY).astimezone(timezone.utc)


class Calendar:
    """Ordered session dates. `sessions` are ascending dates known as of the construction time."""

    def __init__(self, sessions):
        self.sessions = sorted(set(sessions))

    def first_after(self, t: datetime) -> date | None:
        """The first session whose open is strictly after `t` (a session that BEGAN before `t` cannot fill a shadow order)."""
        for s in self.sessions:
            if session_open(s) > t:
                return s
        return None

    def lag_sessions(self, bars_as_of: datetime, received_at: datetime) -> int:
        """Sessions that opened after `bars_as_of` and at or before `received_at`."""
        return sum(1 for s in self.sessions if bars_as_of < session_open(s) <= received_at)


def from_source(source, symbol: str, start: date, asof: datetime) -> Calendar:
    s = source.series(symbol, start, asof)
    return Calendar(b.date for b in s.bars)


def lookback_start(*times: datetime) -> date:
    return min(t.astimezone(NY).date() for t in times) - timedelta(days=10)
