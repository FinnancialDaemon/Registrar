"""`registrar --plane hub track`: shadow-track every filed thesis with plan and grade every idea (registrar-hub.md section 6, rule
`labelling.hub_shadow` / `hub-shadow-1`).

Per run (prices through the injectable PriceSource, asof = the run's clock, so only data known by then is read; the calendar is the
bars of the owner's `calendar_symbol`):
  * every thesis without a terminal event (tp_hit, sl_hit, time_stop, expired_unfilled) is simulated from the first session that
    BEGINS after its `received_at`; new events are appended (once each: UNIQUE (thesis_id, kind)); a terminal one also writes the
    `outcome` row. A session of the calendar with no bar of the symbol stops that thesis there: nothing is appended for sessions it
    could not read, the job reports `incomplete` and ends `partial`.
  * every idea (a plan or not, any verdict, any visibility) gets `idea_grade` rows for the horizons of 5, 10 and 15 sessions once
    each is reached with complete bars of the symbol and the benchmark. Calendar-day horizons for ETFs are not implemented.
A thesis or idea whose fetch or simulation raises is counted as an error and skipped. Append-only: INSERT only."""
from __future__ import annotations

import dataclasses
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from labelling import LabellingError
from labelling import hub_shadow as HS

from . import clock, plane
from . import hub_calendar as HC
from . import hub_settings as SET

TERMINAL = ("tp_hit", "sl_hit", "time_stop", "expired_unfilled")
HORIZONS = (1, 2, 3, 5, 10, 15)   # D85: DAY/SHORT windows 1-3 added


def run_track(dsn: str, source, *, now: datetime | None = None) -> dict:
    now = now or clock.now()
    started = clock.now()
    res = {"theses": 0, "events": 0, "outcomes": 0, "waiting": 0, "incomplete": 0, "grades": 0, "errors": 0}
    msgs: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        plane.verify(conn, "hub")
        cal_symbol = SET.require(conn, "calendar_symbol", "tracking needs the trading calendar")
        theses = conn.execute(
            "SELECT t.thesis_id, t.plan, i.symbol, i.benchmark, i.plan_date, i.received_at FROM registrar.thesis_version t "
            "JOIN registrar.idea i USING (idea_id) WHERE NOT EXISTS (SELECT 1 FROM registrar.thesis_event e WHERE e.thesis_id = t.thesis_id "
            "AND e.kind = ANY(%s)) ORDER BY t.thesis_id", (list(TERMINAL),)).fetchall()
        ideas = conn.execute(
            "SELECT i.idea_id, i.symbol, i.benchmark, i.plan_date, i.received_at, "
            "ARRAY(SELECT g.horizon FROM registrar.idea_grade g WHERE g.idea_id = i.idea_id) FROM registrar.idea i ORDER BY i.idea_id").fetchall()
        starts = [HC.lookback_start(r[5]) for r in theses] + [HC.lookback_start(r[4]) for r in ideas]
        cache: dict[str, object] = {}
        if not starts:
            _job(conn, started, "ok", res, msgs)
            return res
        start = min(starts)

        def series(sym):
            if sym not in cache:
                raw = source.series(sym, start, now)
                # a bar of a session that has not closed at `now` is partial: the order of events inside it is unknown and an outcome
                # is append-only, so it is not read (D8: only data final as of the run)
                cache[sym] = dataclasses.replace(raw, bars=[b for b in raw.bars if HC.session_close(b.date) <= now])
            return cache[sym]

        cal = HC.Calendar(b.date for b in series(cal_symbol).bars)
        for thesis_id, plan, symbol, bench, plan_date, received_at in theses:
            res["theses"] += 1
            try:
                first = cal.first_after(received_at)
                if first is None:
                    res["waiting"] += 1
                    continue
                s, bs = series(symbol), series(bench)
                hp = HS.hub_plan(plan_date=plan_date, entry_price=plan["entry_price"], stop_price=plan["stop_price"], target_price=plan["target_price"],
                                 entry_valid_until=plan["entry_valid_until"], time_stop_date=plan["time_stop_date"])
                out = HS.simulate_hub(bars=s.bars, plan=hp, sessions=cal.sessions, first_session=first, benchmark_bars=bs.bars, splits=s.splits)
                have = {r[0] for r in conn.execute("SELECT kind FROM registrar.thesis_event WHERE thesis_id = %s", (thesis_id,))}
                published = "published" in have
                with conn.transaction():
                    for e in out.events:
                        if e.kind in have:
                            continue
                        conn.execute("INSERT INTO registrar.thesis_event (thesis_id, kind, at, detail) VALUES (%s,%s,%s,%s)",
                                     (thesis_id, e.kind, HC.session_close(e.date),
                                      Jsonb({"date": e.date.isoformat(), "price": HS.q6(e.price), "rule_version": HS.RULE_VERSION})))
                        res["events"] += 1
                        if published and e.kind != "filed":      # the transactional outbox: a move of a published thesis, same transaction as the event
                            payload = {"thesis_id": thesis_id, "move": e.kind, "url": f"/v1/theses/{thesis_id}"}
                            if e.price is not None:
                                payload["price"] = HS.q6(e.price)
                            conn.execute("INSERT INTO registrar.outbox (kind, subject, ref, event_time, payload) VALUES ('thesis_updated',%s,%s,%s,%s) "
                                         "ON CONFLICT (kind, ref) DO NOTHING", (symbol, f"{thesis_id}:{e.kind}", HC.session_close(e.date), Jsonb(payload)))
                    if out.status in ("closed", "expired_unfilled"):
                        as_of = out.exit_date or hp.entry_valid_until
                        d = out.to_dict()
                        conn.execute(
                            "INSERT INTO registrar.outcome (thesis_id, as_of, rule_version, status, realized_return_pct, r_multiple, mfe_pct, mae_pct, "
                            "excess_pct, \"window\") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (thesis_id, as_of, out.rule_version, out.status, HS.q6(out.realized_return_pct), HS.q6(out.r_multiple), HS.q6(out.mfe_pct),
                             HS.q6(out.mae_pct), HS.q6(out.excess_pct), Jsonb({**d["window"], "benchmark_return_pct": d["benchmark_return_pct"], "notes": d["notes"],
                                                    "fill_date": d["fill_date"], "fill_price": d["fill_price"], "exit_date": d["exit_date"],
                                                    "exit_price": d["exit_price"]})))
                        res["outcomes"] += 1
                if not out.complete:
                    res["incomplete"] += 1
            except (LabellingError, Exception) as e:  # noqa: BLE001 - one bad thesis or feeder error must not stop the others
                res["errors"] += 1
                msgs.append(f"thesis {thesis_id}: {e.__class__.__name__}: {e}"[:200])

        for idea_id, symbol, bench, plan_date, received_at, done in ideas:
            todo = [h for h in HORIZONS if f"{h}_sessions" not in done]
            if not todo:
                continue
            try:
                first = cal.first_after(received_at)
                if first is None:
                    continue
                s, bs = series(symbol), series(bench)
                for g in HS.grade_idea(bars=s.bars, benchmark_bars=bs.bars, sessions=cal.sessions, first_session=first, plan_date=plan_date,
                                       splits=s.splits, horizons=todo):
                    conn.execute("INSERT INTO registrar.idea_grade (idea_id, horizon, rule_version, excess_pct, symbol_return_pct, benchmark_return_pct, as_of) "
                                 "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                 (idea_id, f"{g.horizon}_sessions", HS.RULE_VERSION, HS.q6(g.excess_pct), HS.q6(g.symbol_return_pct), HS.q6(g.benchmark_return_pct), g.end_date))
                    res["grades"] += 1
            except (LabellingError, Exception) as e:  # noqa: BLE001
                res["errors"] += 1
                msgs.append(f"idea {idea_id}: {e.__class__.__name__}: {e}"[:200])
        _job(conn, started, "ok" if not res["errors"] and not res["incomplete"] else ("fail" if res["errors"] and res["errors"] >= res["theses"] + len(ideas) else "partial"),
             res, msgs)
    return res


def _job(conn, started, status, res, msgs):
    conn.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status, detail) VALUES ('hub_track',%s,%s,%s,%s)",
                 (started, clock.now(), status, Jsonb({**res, "complete": res["incomplete"] == 0, "rule_version": HS.RULE_VERSION, "errors_sample": msgs[:5]})))
