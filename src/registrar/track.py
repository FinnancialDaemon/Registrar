"""The live shadow tracker: simulate every filed version with `labelling`, store the result, label matured versions.

  run_track  -> registrar.tracking (+ registrar.plan_refs): one row per (sim order, rule version) result that differs from the
                previous one. A rerun on newer or revised bars that changes the result is a NEW row; nothing is overwritten.
  run_label  -> registrar.outcomes: written once a version's label is final (hit, miss, not_triggered; no_data only for a
                delisted name); an unchanged result adds nothing, a changed one adds a row.

Both write registrar.job_runs. Prices come through the injectable `PriceSource`. Reads are bounded by `asof` = the run's clock.
A version whose price fetch or simulation fails is counted as an error and skipped; the job is then `partial` and never
writes a guessed result."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from labelling import LabellingError, Success, simulate

from . import bundle as B
from . import clock, rules
from .prices import PriceSourceError

NY = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)
FINAL_LABELS = ("hit", "miss", "not_triggered", "no_data")
LOOKBACK_DAYS = 10


def _utc(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=NY).astimezone(timezone.utc)


def first_session(frozen_at: datetime) -> date:
    """First regular session whose open (09:30 ET) is not before `frozen_at`: never the same-day past."""
    et = frozen_at.astimezone(NY)
    return et.date() if et.time() <= OPEN else et.date() + timedelta(days=1)


def ref_price(bars, as_of: datetime):
    """The last bar whose regular-session close (16:00 ET) is at or before `as_of`, else None."""
    ok = [b for b in bars if _utc(b.date, CLOSE) <= as_of]
    return max(ok, key=lambda b: b.date) if ok else None


def _skippable(symbol: str, series, as_of: datetime) -> list[str]:
    """The impossible bars of `series` that this version may ignore, named. Only bars older than its reference price are
    ignored: the reference bar and every later one are what grading reads, so one of those missing stops the version."""
    if not series.rejected:
        return []
    ref = ref_price(series.bars, as_of)
    used = [d for d in series.rejected if ref is None or d >= ref.date]
    if used:
        raise PriceSourceError(f"DataFeeder sent a malformed bar for {symbol} on {used[0]}, which grading would use")
    return [f"{symbol} {d.isoformat()}" for d in series.rejected]


def _decision_cutoff(outcome, bars, first: date, window: int):
    if outcome.entry is not None:
        return _utc(outcome.entry.date, OPEN)
    if outcome.label == "not_triggered":
        sess = sorted(b.date for b in bars if b.date >= first)
        if sess:
            return _utc(sess[window - 1] if len(sess) >= window else sess[-1], CLOSE)
    return None


def _money(x):
    return None if x is None else Decimal(str(x))


def _load(conn, rv, instance_id):
    sql = ("SELECT s.id, v.id, v.subject, v.benchmark, v.direction, v.frozen_at, v.as_of, v.plan_json, v.success_json, v.horizon_sessions, l.instance_id "
           "FROM registrar.sim_orders s JOIN registrar.thesis_versions v ON v.id = s.version_id JOIN registrar.lineages l ON l.id = v.lineage_id "
           + ("WHERE l.instance_id = %s " if instance_id else "") + "ORDER BY v.id")
    return conn.execute(sql, (instance_id,) if instance_id else ()).fetchall()


def _job(conn, job, started, status, detail):
    conn.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status, detail) VALUES (%s,%s,%s,%s,%s)",
                 (job, started, clock.now(), status, Jsonb(detail)))


def _latest_tracking(conn, sim_id, rv):
    return conn.execute("SELECT id, status, label, outcome_hash, outcome_json FROM registrar.tracking WHERE sim_order_id = %s AND rule_version = %s "
                        "ORDER BY id DESC LIMIT 1", (sim_id, rv)).fetchone()


def _settled(row) -> bool:
    if row is None:
        return False
    _, status, label, _, js = row
    if label == "no_data":
        return bool((js.get("series") or {}).get("delisted"))
    return label in FINAL_LABELS and status in ("closed", "not_triggered")


def run_track(dsn: str, source, *, rule_version: int | None = None, rerun: bool = False, now: datetime | None = None,
              instance_id: str | None = None) -> dict:
    now = now or clock.now()
    started = clock.now()
    res = {"examined": 0, "written": 0, "unchanged": 0, "settled_skipped": 0, "errors": 0}
    messages: list[str] = []
    skipped: set[str] = set()
    with psycopg.connect(dsn, autocommit=True) as conn:
        rv, params = rules.get(conn, rule_version)
        rule = rules.to_rule(rv, params)
        cache: dict[str, object] = {}
        versions = _load(conn, rv, instance_id)
        # one fetch per symbol, from the EARLIEST start any version needs: versions are not ordered by as_of (a late ingest of an
        # older thesis), and a series cut at the first version's start would lose the older one's reference-price bars
        starts: dict[str, date] = {}
        for _s, _v, subject, bench, _d, _f, as_of, *_r in versions:
            st = as_of.date() - timedelta(days=LOOKBACK_DAYS)
            for sym in (subject, bench):
                starts[sym] = min(st, starts.get(sym, st))

        def series(sym, _start):
            if sym not in cache:
                cache[sym] = source.series(sym, starts[sym], now)
            return cache[sym]

        for sim_id, vid, subject, bench, direction, frozen_at, as_of, plan, succ, horizon, _inst in versions:
            res["examined"] += 1
            last = _latest_tracking(conn, sim_id, rv)
            if not rerun and _settled(last):
                res["settled_skipped"] += 1
                continue
            try:
                start = as_of.date() - timedelta(days=LOOKBACK_DAYS)
                s, bs = series(subject, start), series(bench, start)
                ignored = _skippable(subject, s, as_of) + _skippable(bench, bs, as_of)
                first = first_session(frozen_at)
                ref = ref_price(s.bars, as_of)
                out = simulate(bars=s.bars, plan=plan, rule=rule, direction=direction, first_session=first,
                               ref_price=ref.close if ref else None,
                               success=Success(succ["metric"], Decimal(str(succ["threshold_pct"])), int(succ["window_sessions"])),
                               horizon_sessions=horizon, benchmark_bars=bs.bars, splits=s.splits, delisted=s.delisted, bars_asof=s.bars_asof)
            except (LabellingError, Exception) as e:  # noqa: BLE001 - one bad version or feeder error must not stop the others
                res["errors"] += 1
                messages.append(f"version {vid}: {e.__class__.__name__}: {e}"[:200])
                continue
            skipped.update(ignored)
            js = {**out.to_dict(), "series": {"delisted": bool(s.delisted)}}
            js.pop("bars_asof")
            h = B.sha256(js)
            if last is not None and last[3] == h:
                res["unchanged"] += 1
                continue
            if ref is not None:
                prev = conn.execute("SELECT price, session_date FROM registrar.plan_refs WHERE version_id = %s ORDER BY id DESC LIMIT 1", (vid,)).fetchone()
                if prev is None or prev[0] != ref.close or prev[1] != ref.date:
                    conn.execute("INSERT INTO registrar.plan_refs (version_id, price, session_date, bars_asof, computed_at) VALUES (%s,%s,%s,%s,%s)",
                                 (vid, ref.close, ref.date, s.bars_asof, now))
            full = {**out.to_dict(), "series": js["series"]}
            full["bars_asof"] = s.bars_asof
            d = out
            conn.execute(
                "INSERT INTO registrar.tracking (sim_order_id, rule_version, bars_asof, computed_at, adjustment, status, label, entry_date, entry_price, exit_date, "
                "exit_price, barrier, trade_ret_pct, metric_value, mfe_pct, mae_pct, decision_cutoff, outcome_hash, outcome_json) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (sim_id, rv, s.bars_asof, now, d.adjustment, d.status, d.label,
                 d.entry.date if d.entry else None, d.entry.price if d.entry else None,
                 d.exit.date if d.exit else None, d.exit.price if d.exit else None,
                 d.barrier, d.trade_ret_pct, d.metric_value, d.mfe_pct, d.mae_pct,
                 _decision_cutoff(d, s.bars, first, int(plan["entry_window_sessions"])), h, Jsonb(full)))
            res["written"] += 1
        if skipped:
            res["skipped_bars"] = sorted(skipped)
        status = "ok" if res["errors"] == 0 else ("fail" if res["errors"] == res["examined"] else "partial")
        detail = {"rule_version": rv, **res, "errors_sample": messages[:5]}
        if instance_id:
            detail["instance_id"] = instance_id
        _job(conn, "track", started, status, detail)
    return res


def run_label(dsn: str, *, rule_version: int | None = None, now: datetime | None = None, instance_id: str | None = None) -> dict:
    now = now or clock.now()
    started = clock.now()
    res = {"examined": 0, "written": 0, "unchanged": 0, "pending": 0}
    with psycopg.connect(dsn, autocommit=True) as conn:
        rv, _ = rules.get(conn, rule_version)
        for sim_id, vid, *_rest in _load(conn, rv, instance_id):
            res["examined"] += 1
            t = conn.execute("SELECT id, status, label, outcome_hash, outcome_json, adjustment, bars_asof, metric_value, trade_ret_pct, barrier, mfe_pct, mae_pct "
                             "FROM registrar.tracking WHERE sim_order_id = %s AND rule_version = %s ORDER BY id DESC LIMIT 1", (sim_id, rv)).fetchone()
            if t is None or t[2] not in FINAL_LABELS or (t[2] == "no_data" and not (t[4].get("series") or {}).get("delisted")):
                res["pending"] += 1
                continue
            prev = conn.execute("SELECT outcome_hash FROM registrar.outcomes WHERE version_id = %s AND rule_version = %s ORDER BY id DESC LIMIT 1", (vid, rv)).fetchone()
            if prev is not None and prev[0] == t[3]:
                res["unchanged"] += 1
                continue
            conn.execute("INSERT INTO registrar.outcomes (version_id, rule_version, tracking_id, bars_asof, adjustment, labelled_at, label, metric_value, "
                         "trade_ret_pct, barrier, mfe_pct, mae_pct, outcome_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (vid, rv, t[0], t[6], t[5], now, t[2], t[7], t[8], t[9], t[10], t[11], t[3]))
            res["written"] += 1
        detail = {"rule_version": rv, **res}
        if instance_id:
            detail["instance_id"] = instance_id
        _job(conn, "label", started, "ok", detail)
    return res
