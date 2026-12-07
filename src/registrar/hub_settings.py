"""The Hub's owner numbers. NOTHING here has a default: an unset key is `None` and the code that needs it refuses and names it.
Append-only table registrar.hub_settings; the latest row of a key is in force."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

import psycopg

INT_KEYS = {"max_filing_lag_sessions": 0, "min_sample_size": 1, "bootstrap_seed": 0, "bootstrap_resamples": 100,
            "gate_min_closed_filled": 1, "gate_min_span_days": 1}   # key -> lowest allowed whole number
KEYS = ("max_filing_lag_sessions", "calendar_symbol", "min_sample_size", "confidence_level", "bootstrap_seed", "bootstrap_resamples",
        "gate_min_closed_filled", "gate_min_span_days", "gate_min_mean_excess_pct")
GATE_KEYS = ("gate_min_closed_filled", "gate_min_span_days", "gate_min_mean_excess_pct", "confidence_level", "bootstrap_seed", "bootstrap_resamples")
MAX_RESAMPLES = 200_000
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")


class SettingMissing(RuntimeError):
    def __init__(self, key: str, why: str):
        self.key = key
        super().__init__(f"refused: hub setting {key} is not set ({why}); set it with `registrar --plane hub settings set {key} VALUE`")


def validate(key: str, value: str) -> str:
    if key not in KEYS:
        raise ValueError(f"unknown setting {key!r}; one of {list(KEYS)}")
    v = str(value).strip()
    if key in INT_KEYS:
        if not re.fullmatch(r"\d{1,9}", v) or int(v) < INT_KEYS[key]:
            raise ValueError(f"{key} must be a whole number >= {INT_KEYS[key]}")
        if key == "bootstrap_resamples" and int(v) > MAX_RESAMPLES:
            raise ValueError(f"bootstrap_resamples must be at most {MAX_RESAMPLES}")
        return str(int(v))
    if key in ("confidence_level", "gate_min_mean_excess_pct"):
        try:
            d = Decimal(v)
        except InvalidOperation:
            raise ValueError(f"{key} must be a decimal number") from None
        if not d.is_finite() or len(v) > 20 or "E" in v.upper():
            raise ValueError(f"{key} must be a plain decimal number")
        if key == "confidence_level" and not Decimal("0.5") <= d < 1:
            raise ValueError("confidence_level must be at least 0.5 and below 1 (for example 0.95)")
        return format(d, "f")
    if not SYMBOL_RE.fullmatch(v):
        raise ValueError("calendar_symbol must be a ticker symbol")
    return v


def set_value(dsn: str, key: str, value: str) -> str:
    v = validate(key, value)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO registrar.hub_settings (key, value) VALUES (%s, %s)", (key, v))
    return v


def get(conn, key: str) -> str | None:
    r = conn.execute("SELECT value FROM registrar.hub_settings WHERE key = %s ORDER BY id DESC LIMIT 1", (key,)).fetchone()
    return r[0] if r else None


def show_reader(conn) -> dict:
    """Like `show`, through the reader's view (registrar_ro has no right on the base table)."""
    have = dict(conn.execute("SELECT key, value FROM registrar.reader_settings").fetchall())
    return {k: have.get(k) for k in KEYS}


def require(conn, key: str, why: str) -> str:
    v = get(conn, key)
    if v is None:
        raise SettingMissing(key, why)
    return v


def show(conn) -> dict:
    return {k: get(conn, k) for k in KEYS}


def require_many(conn, keys, why: str) -> dict:
    """{key: value} for all `keys`; raises SettingMissing naming the FIRST missing one (see `missing` for all of them)."""
    return {k: require(conn, k, why) for k in keys}


def missing(conn, keys) -> list[str]:
    return [k for k in keys if get(conn, k) is None]
