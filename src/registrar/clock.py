"""The one source of 'now' for application code: timezone-aware UTC. Tests freeze it with `frozen`.
(The database's own ingest_time is set by the server and never comes from here.)"""
from contextlib import contextmanager
from datetime import datetime, timezone

_frozen: datetime | None = None
_frozen_db_clock = False      # a frozen (simulated) clock also bounds claimed times by the database's real clock only when asked


def now() -> datetime:
    return _frozen if _frozen is not None else datetime.now(timezone.utc)


def db_clock_bounds() -> bool:
    """True when the database's own clock must also bound a claimed freeze/verdict time: always in real use; under `frozen` (simulated
    time in tests, where the fixtures live in the "future" of the real database clock) only with `db_clock=True`."""
    return _frozen is None or _frozen_db_clock


@contextmanager
def frozen(at: datetime, *, db_clock: bool = False):
    global _frozen, _frozen_db_clock
    if at.tzinfo is None:
        raise ValueError("frozen time must be timezone-aware")
    prev, _frozen = _frozen, at
    prev_db, _frozen_db_clock = _frozen_db_clock, db_clock
    try:
        yield
    finally:
        _frozen, _frozen_db_clock = prev, prev_db
