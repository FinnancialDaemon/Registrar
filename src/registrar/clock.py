"""The one source of 'now' for application code: timezone-aware UTC. Tests freeze it with `frozen`.
(The database's own ingest_time is set by the server and never comes from here.)"""
from contextlib import contextmanager
from datetime import datetime, timezone

_frozen: datetime | None = None


def now() -> datetime:
    return _frozen if _frozen is not None else datetime.now(timezone.utc)


@contextmanager
def frozen(at: datetime):
    global _frozen
    if at.tzinfo is None:
        raise ValueError("frozen time must be timezone-aware")
    prev, _frozen = _frozen, at
    try:
        yield
    finally:
        _frozen = prev
