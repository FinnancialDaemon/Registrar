"""Shared helpers for the S4 tests: the real-shape Analysts bundle fixture, re-sealing, and a fake price source."""
import copy
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from labelling import bar
from registrar.prices import Series

FIXTURE = Path(__file__).with_name("fixtures") / "analysts_bundle_full.json"
INSTANCE = "an-0123456789abcdef0123456789abcdef"
OTHER_INSTANCE = "an-" + "f" * 32
CLOCK_INGEST = datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc)   # before the first session, after every freeze in the fixture


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(obj) -> str:
    return hashlib.sha256(canon(obj).encode("utf-8")).hexdigest()


def full() -> dict:
    return json.loads(FIXTURE.read_text())


def seal(rows, instance_id=INSTANCE) -> dict:
    """An envelope the way Analysts' pending_bundle builds it (count, first/last id, sha over the rows only)."""
    rows = copy.deepcopy(rows)
    env = {"format": "analysts-outbox/1", "instance_id": instance_id, "generated_at": "2026-11-28T12:00:00Z", "count": len(rows),
           "first_id": rows[0]["id"] if rows else None, "last_id": rows[-1]["id"] if rows else None, "bundle_sha256": sha(rows)}
    return {"envelope": env, "pending": rows}


def dumps(bundle) -> bytes:
    return json.dumps(bundle, sort_keys=True).encode()


def rows(*ids):
    return [r for r in full()["pending"] if r["id"] in ids]


def row(i):
    return copy.deepcopy(rows(i)[0])


def reseal_row(r):
    """After editing a frozen_thesis row's content: keep content_hash honest (a legitimate bundle)."""
    r["payload"]["content_hash"] = sha(r["payload"]["content"])
    return r


def relabel(rs, origin):
    """The same rows filed under another origin: content and payload origin changed, content hashes kept honest everywhere."""
    out, hashes = copy.deepcopy(rs), {}
    for r in out:
        if r["kind"] == "frozen_thesis":
            old = r["payload"]["content_hash"]
            r["payload"]["origin"] = r["payload"]["content"]["origin"] = origin
            hashes[old] = reseal_row(r)["payload"]["content_hash"]
    for r in out:
        r["payload"]["content_hash"] = hashes.get(r["payload"]["content_hash"], r["payload"]["content_hash"])
    return out


# ---------------------------------------------------------------------------------------------------- prices
def sessions(start, n, skip=(date(2026, 11, 26),)):
    d, out = start, []
    while len(out) < n:
        if d.weekday() < 5 and d not in skip:
            out.append(d)
        d += timedelta(days=1)
    return out


def flat(symbol_dates, px):
    return [bar(d, px, px, px, px) for d in symbol_dates]


class FakePrices:
    """PriceSource: series per symbol; only bars dated on or before the asof date are visible (like DataFeeder asof)."""

    def __init__(self, data: dict, delisted=()):
        self.data, self.delisted, self.calls = data, set(delisted), []

    def series(self, symbol, start, asof):
        self.calls.append((symbol, start, asof))
        bars = [b for b in self.data.get(symbol, []) if b.date <= asof.date()]
        return Series(bars=bars, splits=[], delisted=symbol in self.delisted,
                      bars_asof=(bars[-1].date.isoformat() if bars else "none"))


def market(extra_nvda=None):
    """NVDA path built by hand (see test_track_pg). SOXX/SPY flat so excess == return. AAPL never trades below 200."""
    ds = sessions(date(2026, 11, 9), 22)       # Mon 11-09 ... through ~12-08
    nv = {
        date(2026, 11, 9): (188, 190, 186, 188), date(2026, 11, 10): (187, 189, 185, 188),
        date(2026, 11, 11): (189, 192, 188, 191),   # close 191 >= 190: the close_above entry is true, fills at the next open
        date(2026, 11, 12): (192, 195, 191, 194),   # entry fill 192 (next_open)
        date(2026, 11, 13): (194, 198, 193, 197), date(2026, 11, 16): (197, 201, 196, 200),
        date(2026, 11, 17): (200, 206, 199, 205),   # high 206 >= 205: v1 target touched at 205
    }
    bars = []
    for d in ds:
        bars.append(bar(d, *nv[d]) if d in nv else bar(d, 205, 205, 205, 205))
    return {"NVDA": bars, "SOXX": flat(ds, 100), "SPY": flat(ds, 100), "AAPL": flat(ds, 210)}


# ---------------------------------------------------------------------------------------------------- S6: rules with provenance
PROV_OFF = {"analyst": [], "user": [], "earnings_filter": []}
GOOD_RULES = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5], "adjustment": "as_traded"}


def add_rules(dsn, provenance_required=None, note="test example, not a recommendation", **extra):
    """A complete rules row. Ingest of a frozen thesis needs a provenance rule; tests state it explicitly (PROV_OFF = no enforcement)."""
    from registrar import rules
    params = {**GOOD_RULES, **extra}
    params["provenance_required"] = PROV_OFF if provenance_required is None else provenance_required
    return rules.add(dsn, params, note=note)


def backdate_ingest(owner_dsn, instance_id, at):
    """TEST ONLY, test database only: the server stamps ingest_time (a client cannot), and the fixtures are dated in the past, so a
    test that needs 'filed before the decision cutoff' moves the stamp as the table owner, then restores the guards."""
    import psycopg
    with psycopg.connect(owner_dsn, autocommit=True) as c:
        c.execute("ALTER TABLE registrar.thesis_versions DISABLE TRIGGER USER")
        try:
            c.execute("UPDATE registrar.thesis_versions SET ingest_time = %s WHERE lineage_id IN (SELECT id FROM registrar.lineages WHERE instance_id = %s)",
                      (at, instance_id))
        finally:
            c.execute("ALTER TABLE registrar.thesis_versions ENABLE TRIGGER USER")


def backdate_verdicts(owner_dsn, instance_id, at):
    """TEST ONLY, test database only: like backdate_ingest, for counsel_verdicts.ingest_time (the server stamps it)."""
    import psycopg
    with psycopg.connect(owner_dsn, autocommit=True) as c:
        c.execute("ALTER TABLE registrar.counsel_verdicts DISABLE TRIGGER USER")
        try:
            c.execute("UPDATE registrar.counsel_verdicts SET ingest_time = %s WHERE filing_id IN (SELECT id FROM registrar.filings WHERE instance_id = %s)",
                      (at, instance_id))
        finally:
            c.execute("ALTER TABLE registrar.counsel_verdicts ENABLE TRIGGER USER")
