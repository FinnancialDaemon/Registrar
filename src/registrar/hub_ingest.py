"""`registrar --plane hub ingest`: the Hub's only writer of the record (registrar-hub.md section 5, IF-S24 Hub side).

Reads `<desk>/outbox/*.bundle.json` (default <home>/desk) that have no receipt in `<desk>/receipts/<key>.receipt`, where key is the
envelope's bundle_sha256 (the sha256 of the file's bytes when the envelope is unusable). Per file, in order: envelope check ->
duplicate (dedupe on bundle_sha256) -> closed-schema re-validation -> late-filing guard (D40) -> ONE transaction inserting idea,
drafts, verdicts, the thesis version and its `filed` event (plus `published` when approved) -> receipt. A rejection is an
append-only `rejection` row plus a `rejected:<code>` receipt, never silent. A crash between the commit and the receipt re-runs,
finds the bundle_sha256 and writes the receipt only (`duplicate`).

Refuses EVERYTHING, naming the setting, when `max_filing_lag_sessions` (the owner's number, no default) or `calendar_symbol` is
unset. `received_at` is stamped here from `clock.now()`; the Desk's clock is never used. An approved thesis also gets its `thesis_published`
outbox row in the same transaction (migration 0031); if that row cannot be written nothing of the bundle is stored."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import clock, plane
from . import hub_bundle as HB
from . import hub_calendar as HC
from . import hub_settings as HS

LOCK_KEY = 7_352_007
HORIZON_CLASS = "SWING"      # the only horizon class the Hub code has (LONG_TERM ETF plans are not built)


@dataclass
class Result:
    file: str
    key: str
    result: str              # ingested | duplicate | rejected:<code>
    reason: str = ""


def _receipt_path(desk: Path, key: str) -> Path:
    return desk / "receipts" / f"{key}.receipt"


def _write_receipt(desk: Path, key: str, result: str, at: datetime, file: str) -> None:
    d = desk / "receipts"
    d.mkdir(parents=True, exist_ok=True)
    body = HB.canonical({"bundle_sha256": key, "result": result, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "file": file}) + "\n"
    tmp = d / f".{key}.tmp"
    tmp.write_text(body)
    os.replace(tmp, _receipt_path(desk, key))


def _reject(conn, key: str, now: datetime, reason: str, detail: dict) -> None:
    if conn.execute("SELECT 1 FROM registrar.rejection WHERE bundle_sha256 = %s AND reason = %s", (key, reason)).fetchone():
        return
    conn.execute("INSERT INTO registrar.rejection (bundle_sha256, at, reason, detail) VALUES (%s,%s,%s,%s)", (key, now, reason, Jsonb(detail)))


def calendar_from_source(source):
    """A `calendar_for(symbol, start, asof)` callable over a PriceSource (the benchmark-bars calendar of hub_calendar)."""
    return lambda symbol, start, asof: HC.from_source(source, symbol, start, asof)


def ingest_dir(dsn: str, desk: Path, calendar_for, *, now: datetime | None = None) -> list[Result]:
    """`calendar_for(symbol, start, asof) -> hub_calendar.Calendar`, injectable (a fake in tests)."""
    started = clock.now()
    out: list[Result] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        plane.verify(conn, "hub")
        max_lag = int(HS.require(conn, "max_filing_lag_sessions", "ingest cannot judge a late filing without the owner's number"))
        cal_symbol = HS.require(conn, "calendar_symbol", "the sessions of the late-filing guard and of fills come from this symbol's bars")
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            for f in sorted((desk / "outbox").glob("*.bundle.json")) if (desk / "outbox").is_dir() else []:
                r = _one(conn, desk, f, max_lag, cal_symbol, calendar_for, now or clock.now())
                if r is not None:
                    out.append(r)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        counts: dict[str, int] = {}
        for r in out:
            counts[r.result.split(":")[0]] = counts.get(r.result.split(":")[0], 0) + 1
        conn.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status, detail) VALUES ('hub_ingest',%s,%s,'ok',%s)",
                     (started, clock.now(), Jsonb(counts)))
    return out


def _one(conn, desk: Path, f: Path, max_lag: int, cal_symbol: str, calendar_for, now: datetime) -> Result | None:
    data = f.read_bytes()
    try:
        env, b = HB.load(data)
        key = env["bundle_sha256"]
    except HB.HubRejected as e:
        key = HB.sha256_bytes(data)
        if _receipt_path(desk, key).exists():
            return None
        _reject(conn, key, now, str(e), {"file": f.name})
        _write_receipt(desk, key, f"rejected:{e.code}", now, f.name)
        return Result(f.name, key, f"rejected:{e.code}", str(e))
    if _receipt_path(desk, key).exists():
        return None
    if conn.execute("SELECT 1 FROM registrar.idea WHERE bundle_sha256 = %s", (key,)).fetchone():
        _write_receipt(desk, key, "duplicate", now, f.name)
        return Result(f.name, key, "duplicate")
    prior = conn.execute("SELECT reason FROM registrar.rejection WHERE bundle_sha256 = %s ORDER BY id LIMIT 1", (key,)).fetchone()
    if prior:     # rejected before a crash, no receipt yet: the same answer, no second row
        code = prior[0].split(":")[0]
        _write_receipt(desk, key, f"rejected:{code}", now, f.name)
        return Result(f.name, key, f"rejected:{code}", prior[0])
    try:
        p = HB.validate(env, b)
        _late_guard(p, max_lag, cal_symbol, calendar_for, now)
        _insert(conn, p, key, now)
    except HB.HubRejected as e:
        _reject(conn, key, now, str(e), {"file": f.name})
        _write_receipt(desk, key, f"rejected:{e.code}", now, f.name)
        return Result(f.name, key, f"rejected:{e.code}", str(e))
    _write_receipt(desk, key, "ingested", now, f.name)
    return Result(f.name, key, "ingested")


def _late_guard(p: HB.Parsed, max_lag: int, cal_symbol: str, calendar_for, now: datetime) -> None:
    if p.bars_as_of > now:
        raise HB.HubRejected("late_filing", "bars_as_of is later than received_at")
    cal = calendar_for(cal_symbol, HC.lookback_start(p.bars_as_of), now)
    if not cal.sessions:     # an unreadable calendar would count zero sessions of lag and wave a stale bundle through: refuse the run
        raise RuntimeError(f"the calendar symbol {cal_symbol} has no sessions to judge a late filing by (no bars from the price source); nothing was decided")
    lag = cal.lag_sessions(p.bars_as_of, now)
    if lag > max_lag:
        raise HB.HubRejected("late_filing", f"bars_as_of is {lag} sessions old at received_at, more than max_filing_lag_sessions={max_lag}")


def _insert(conn, p: HB.Parsed, key: str, now: datetime) -> None:
    i, b = p.idea, p.bundle
    try:
        with conn.transaction():
            conn.execute("INSERT INTO registrar.idea (idea_id, origin, symbol, benchmark, plan_date, bars_as_of, received_at, visibility, bundle_sha256) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (i["idea_id"], i["origin"], i["symbol"], i["benchmark"], p.plan_date, p.bars_as_of, now, i["visibility"], key))
            for d in b["drafts"]:
                conn.execute("INSERT INTO registrar.draft (draft_id, idea_id, n, body, validator) VALUES (%s,%s,%s,%s,%s)",
                             (d["draft_id"], i["idea_id"], d["n"], Jsonb(d["body"]), Jsonb(d["validator"])))
            for v in b["verdicts"]:
                conn.execute("INSERT INTO registrar.verdict (verdict_id, draft_id, round, verdict, concerns) VALUES (%s,%s,%s,%s,%s)",
                             (v["verdict_id"], v["draft_id"], v["round"], v["verdict"], Jsonb(v["concerns"])))
            t = b["thesis"]
            if t is not None:
                conn.execute("INSERT INTO registrar.thesis_version (thesis_id, version, idea_id, draft_id, plan, derived, snapshot, evidence) "
                             "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                             (t["thesis_id"], t["version"], i["idea_id"], t["draft_id"], Jsonb(t["plan"]), Jsonb(t["derived"]),
                              Jsonb(t["snapshot"]), Jsonb(p.thesis_evidence)))
                conn.execute("INSERT INTO registrar.thesis_event (thesis_id, kind, at, detail) VALUES (%s,'filed',%s,%s)",
                             (t["thesis_id"], now, Jsonb({"bundle_sha256": key})))
                if p.approved:
                    conn.execute("INSERT INTO registrar.thesis_event (thesis_id, kind, at, detail) VALUES (%s,'published',%s,%s)",
                                 (t["thesis_id"], now, Jsonb({})))
                    # the transactional outbox: the only route to the event (a fact EventHub's registry knows: ids, ticker, times, no model text).
                    # `strategy` is not sent: the bundle carries none (open item for the owner)
                    conn.execute("INSERT INTO registrar.outbox (kind, subject, ref, event_time, payload) VALUES ('thesis_published',%s,%s,%s,%s)",
                                 (i["symbol"], t["thesis_id"], now, Jsonb({"thesis_id": t["thesis_id"], "horizon": HORIZON_CLASS, "origin": i["origin"],
                                                                           "url": f"/v1/theses/{t['thesis_id']}"})))
    except psycopg.errors.IntegrityError as e:
        raise HB.HubRejected("conflict", f"{e.__class__.__name__}: an id of this bundle already exists in the record") from None
    except psycopg.errors.DataError as e:      # a value the database cannot store (e.g. NUL in jsonb): a rejection, never a stopped run
        raise HB.HubRejected("schema", f"{e.__class__.__name__}: a value cannot be stored") from None


def format_results(rs: list[Result]) -> str:
    return "\n".join(f"{r.file}: {r.result}" + (f" ({r.reason})" if r.reason else "") for r in rs) or "no unreceipted bundles"
