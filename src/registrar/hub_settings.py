"""The Hub's owner numbers. NOTHING here has a default: an unset key is `None` and the code that needs it refuses and names it.
Append-only table registrar.hub_settings; the latest row of a key is in force."""
from __future__ import annotations

import re

import psycopg

KEYS = ("max_filing_lag_sessions", "calendar_symbol")
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")


class SettingMissing(RuntimeError):
    def __init__(self, key: str, why: str):
        self.key = key
        super().__init__(f"refused: hub setting {key} is not set ({why}); set it with `registrar --plane hub settings set {key} VALUE`")


def validate(key: str, value: str) -> str:
    if key not in KEYS:
        raise ValueError(f"unknown setting {key!r}; one of {list(KEYS)}")
    v = str(value).strip()
    if key == "max_filing_lag_sessions":
        if not re.fullmatch(r"\d{1,4}", v):
            raise ValueError("max_filing_lag_sessions must be a whole number of sessions >= 0")
        return str(int(v))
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


def require(conn, key: str, why: str) -> str:
    v = get(conn, key)
    if v is None:
        raise SettingMissing(key, why)
    return v


def show(conn) -> dict:
    return {k: get(conn, k) for k in KEYS}
