"""The user's politics for the shadow tracker, stored as append-only rows in registrar.rules (a new version = a new row).

Nothing here has a default value: every number is the user's. Shipped examples are labelled "example, not a recommendation"."""
from __future__ import annotations

from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb

from labelling import Rule

from . import provenance

REQUIRED = ("slippage_bps", "commission_per_order", "notional", "track_sessions", "adjustment")
OPTIONAL = ("min_sample", "max_ingest_lag_hours", "provenance_required")


class RulesError(ValueError):
    pass


class NoRules(Exception):
    pass


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate(params, *, stored: bool = False) -> dict:
    """Strict by default (what `add` accepts). `stored=True` is for a row already in the database, whose provenance_required may
    predate the origin `earnings_filter` (provenance.validate_rule)."""
    if not isinstance(params, dict):
        raise RulesError("rules must be a JSON object")
    if extra := set(params) - set(REQUIRED) - set(OPTIONAL):
        raise RulesError(f"unknown rule key(s): {sorted(extra)}")
    if missing := [k for k in REQUIRED if k not in params]:
        raise RulesError(f"missing rule(s): {missing}: every value is yours, nothing has a default")
    for k in ("slippage_bps", "commission_per_order"):
        if not _num(params[k]) or params[k] < 0:
            raise RulesError(f"{k} must be a number >= 0")
    if not _num(params["notional"]) or params["notional"] <= 0:
        raise RulesError("notional must be a number > 0")
    ts = params["track_sessions"]
    if not isinstance(ts, list) or not ts or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in ts):
        raise RulesError("track_sessions must be a non-empty list of integers >= 1")
    if not isinstance(params["adjustment"], str) or not params["adjustment"].strip():
        raise RulesError("adjustment (the corporate-action policy label) must be non-empty text")
    if "min_sample" in params and (isinstance(params["min_sample"], bool) or not isinstance(params["min_sample"], int) or params["min_sample"] < 1):
        raise RulesError("min_sample must be an integer >= 1")
    if "max_ingest_lag_hours" in params and (not _num(params["max_ingest_lag_hours"]) or params["max_ingest_lag_hours"] <= 0):
        raise RulesError("max_ingest_lag_hours must be a number > 0")
    if "provenance_required" in params:
        try:
            provenance.validate_rule(params["provenance_required"], stored=stored)
        except provenance.ProvenanceError as e:
            raise RulesError(str(e)) from None
    return params


def add(dsn: str, params: dict, note: str = "") -> int:
    validate(params)
    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute("INSERT INTO registrar.rules (params, note) VALUES (%s, %s) RETURNING version", (Jsonb(params), note)).fetchone()[0]


def get(conn, version: int | None = None) -> tuple[int, dict]:
    if version is None:
        row = conn.execute("SELECT version, params FROM registrar.rules ORDER BY version DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT version, params FROM registrar.rules WHERE version = %s", (version,)).fetchone()
    if row is None:
        raise NoRules("no rules" if version is None else f"no rules version {version}: add one with `registrar rules add --from FILE`")
    return row[0], row[1]


def to_rule(version: int, params: dict) -> Rule:
    p = validate(params, stored=True)
    D = lambda x: Decimal(str(x))  # noqa: E731
    return Rule(f"r{version}", D(p["slippage_bps"]), D(p["commission_per_order"]), D(p["notional"]),
                tuple(p["track_sessions"]), p["adjustment"])
