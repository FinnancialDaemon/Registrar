"""Registrar-Hub shadow-order labelling (registrar-hub.md section 6, design.md 4.6 S13), pure. Rule version `hub-shadow-1`.

A NEW mode beside `labelling.simulate` (which is the v1.4 mode and is not touched). Decimal only, standard library only.
Long swing stocks only: the shadow order is a limit buy. Deterministic: the same inputs give a byte-identical `to_json()`.

Inputs are explicit, nothing is read from anywhere: `bars` and `benchmark_bars` are raw regular-session OHLC as traded; `sessions` is
the ordered trading calendar from the first eligible session on (supplied by the caller, who also decides `first_session`: the first
session that BEGINS after `received_at`, so nothing before the filing can fill); `splits` rescale the plan's prices.

Rules (choices where the blueprint is silent are marked ASSUMED; each is also listed in registrar-hub.md):
 H1  Fill: on the first session (>= first_session, <= entry_valid_until) whose low <= entry price, at min(open, entry price).
 H2  Never filled: the order expires when a session after `entry_valid_until` is reached, or at the close of the session equal to it.
     The `expired_unfilled` event is dated `entry_valid_until`.
 H3  Fill session: only a stop is checked (low <= stop): exit at the stop price (O3); a target touched on the fill session is ignored
     (the order of events inside the bar is unknown). ASSUMED: if the fill itself is at or below the stop (an open gap), the exit is
     at the fill price (min(stop, fill)): an exit above the fill price from a stop is not possible.
 H4  Later sessions, in this order: open <= stop exits at the open (sl_hit); open >= target exits at the target (tp_hit); low <= stop
     exits at the stop (sl_hit, so a bar touching both is a stop); high >= target exits at the target (tp_hit).
 H5  Time stop: exit at the close of `time_stop_date`. ASSUMED: if that date is not a session, the first session after it.
 H6  Splits: bars stay raw; the plan's prices are divided, per session, by the product of the ratios of the splits with
     plan_date < ex_date <= session. Prices are put back in plan-date terms (multiplied by that product) for every return.
 H7  Dividends are ignored in barriers (stated in `window`).
 H8  Returns in percent of the fill price (plan-date terms). r_multiple = (exit - fill) / (fill - stop price); None when
     fill <= stop price. MFE >= 0 and MAE <= 0 over the holding period on these points: fill session {fill, exit price or close};
     a later session {low, high}; an exit session at the stop, a gap or the target {open, exit price}; a time-stop exit session
     the whole bar.
 H9  Excess = realized return minus the benchmark's return from the benchmark OPEN of the fill session to the benchmark CLOSE of
     the exit session (benchmark bars as given, no split handling). None, with a note, when a benchmark bar of the window is missing.
 H10 A session of the calendar with no bar ends processing there: complete=False, nothing is guessed for later sessions.
 H11 `grade_idea`: the grade at horizon n is the symbol's return from the OPEN of the first session to the CLOSE of the n-th
     session (the first session counts as 1), minus the benchmark's over the same sessions. ASSUMED. Only horizons whose sessions all
     have bars (symbol and benchmark) are returned. Calendar-day horizons for ETFs are not implemented.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Context, Decimal, localcontext

from .model import Bar, LabellingError, D, q6

RULE_VERSION = "hub-shadow-1"
CTX = Context(prec=40)
HUNDRED = Decimal(100)
BARRIERS = ("sl_hit", "tp_hit", "time_stop")


@dataclass(frozen=True)
class HubPlan:
    plan_date: date
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    entry_valid_until: date
    time_stop_date: date


def hub_plan(*, plan_date, entry_price, stop_price, target_price, entry_valid_until, time_stop_date) -> HubPlan:
    def dt(x):
        return x if isinstance(x, date) else date.fromisoformat(x)
    p = HubPlan(dt(plan_date), D(entry_price), D(stop_price), D(target_price), dt(entry_valid_until), dt(time_stop_date))
    if not (0 < p.stop_price < p.entry_price < p.target_price):
        raise LabellingError("plan prices must satisfy 0 < stop < entry < target")
    if p.entry_valid_until > p.time_stop_date:
        raise LabellingError("entry_valid_until must not be after time_stop_date")
    if p.entry_valid_until < p.plan_date:
        raise LabellingError("entry_valid_until is before plan_date")
    return p


@dataclass(frozen=True)
class Event:
    kind: str                # entry_triggered | tp_hit | sl_hit | time_stop | expired_unfilled
    date: date
    price: Decimal | None    # raw (as traded) price; None for expired_unfilled

    def to_dict(self):
        return {"kind": self.kind, "date": self.date.isoformat(), "price": q6(self.price)}


@dataclass(frozen=True)
class HubOutcome:
    rule_version: str
    status: str              # pending (not filled yet) | expired_unfilled | open | closed
    complete: bool           # False: a session of the calendar had no bar, processing stopped there
    events: tuple
    fill_date: date | None = None
    fill_price: Decimal | None = None          # raw
    exit_date: date | None = None
    exit_price: Decimal | None = None          # raw
    barrier: str | None = None
    realized_return_pct: Decimal | None = None
    r_multiple: Decimal | None = None
    mfe_pct: Decimal | None = None
    mae_pct: Decimal | None = None
    benchmark_return_pct: Decimal | None = None
    excess_pct: Decimal | None = None
    unrealized_return_pct: Decimal | None = None
    last_session: date | None = None
    window: dict = field(default_factory=lambda: {"dividends": "ignored", "prices": "raw OHLC, plan prices rescaled for splits"})
    notes: tuple = ()

    def to_dict(self) -> dict:
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        return {
            "rule_version": self.rule_version, "status": self.status, "complete": self.complete,
            "events": [e.to_dict() for e in self.events],
            "fill_date": iso(self.fill_date), "fill_price": q6(self.fill_price),
            "exit_date": iso(self.exit_date), "exit_price": q6(self.exit_price), "barrier": self.barrier,
            "realized_return_pct": q6(self.realized_return_pct), "r_multiple": q6(self.r_multiple),
            "mfe_pct": q6(self.mfe_pct), "mae_pct": q6(self.mae_pct),
            "benchmark_return_pct": q6(self.benchmark_return_pct), "excess_pct": q6(self.excess_pct),
            "unrealized_return_pct": q6(self.unrealized_return_pct), "last_session": iso(self.last_session),
            "window": dict(self.window), "notes": list(self.notes),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Grade:
    horizon: int
    end_date: date
    symbol_return_pct: Decimal
    benchmark_return_pct: Decimal
    excess_pct: Decimal

    def to_dict(self):
        return {"horizon": self.horizon, "end_date": self.end_date.isoformat(), "symbol_return_pct": q6(self.symbol_return_pct),
                "benchmark_return_pct": q6(self.benchmark_return_pct), "excess_pct": q6(self.excess_pct)}


def _bar_map(bars) -> dict:
    out: dict = {}
    for b in bars:
        if not isinstance(b, Bar):
            raise LabellingError(f"not a Bar: {b!r}")
        if b.date in out:
            raise LabellingError(f"duplicate bar {b.date}")
        out[b.date] = b
    return out


def _factor_fn(splits, plan_date: date):
    for s in splits:
        if D(s.ratio) <= 0:
            raise LabellingError("split ratio must be > 0")
    rel = sorted((s for s in splits if s.ex_date > plan_date), key=lambda s: s.ex_date)

    def f(d: date) -> Decimal:
        out = Decimal(1)
        for s in rel:
            if s.ex_date <= d:
                out *= D(s.ratio)
        return out
    return f


def _sessions(sessions, first_session: date) -> list[date]:
    seq = list(sessions)
    if seq != sorted(set(seq)):
        raise LabellingError("sessions must be strictly ascending")
    return [d for d in seq if d >= first_session]


def simulate_hub(*, bars, plan: HubPlan, sessions, first_session: date, benchmark_bars=(), splits=()) -> HubOutcome:
    with localcontext(CTX):
        return _run(_bar_map(bars), plan, _sessions(sessions, first_session), _bar_map(benchmark_bars), splits)


def _run(bars: dict, plan: HubPlan, sess: list[date], bench: dict, splits) -> HubOutcome:
    f = _factor_fn(splits, plan.plan_date)
    events: list[Event] = []
    notes: list[str] = []
    fill_raw: Decimal | None = None
    fill_date: date | None = None
    fill_plan: Decimal | None = None
    points: list[Decimal] = []     # plan-date terms
    exit_raw: Decimal | None = None
    exit_date: date | None = None
    barrier: str | None = None
    last: date | None = None
    complete = True
    expired = False

    for s in sess:
        b = bars.get(s)
        if b is None:
            complete = False
            notes.append(f"incomplete_bars:{s.isoformat()}")
            break
        last = s
        k = f(s)
        entry, stop, target = plan.entry_price / k, plan.stop_price / k, plan.target_price / k
        fill_session = False
        if fill_raw is None:
            if s > plan.entry_valid_until:
                events.append(Event("expired_unfilled", plan.entry_valid_until, None))
                expired = True
                break
            if b.low > entry:
                if s >= plan.entry_valid_until:
                    events.append(Event("expired_unfilled", plan.entry_valid_until, None))
                    expired = True
                    break
                continue
            fill_raw, fill_date, fill_plan = min(b.open, entry), s, min(b.open, entry) * k
            events.append(Event("entry_triggered", s, fill_raw))
            points.append(fill_plan)
            fill_session = True
        hit: tuple[str, Decimal, tuple] | None = None
        if fill_session:
            if b.low <= stop:
                hit = ("sl_hit", min(stop, fill_raw), (min(stop, fill_raw),))
        elif b.open <= stop:
            hit = ("sl_hit", b.open, (b.open,))
        elif b.open >= target:
            hit = ("tp_hit", target, (b.open, target))
        elif b.low <= stop:
            hit = ("sl_hit", stop, (b.open, stop))
        elif b.high >= target:
            hit = ("tp_hit", target, (b.open, target))
        if hit is not None:
            barrier, exit_raw, pts = hit
            exit_date = s
            points.extend(p * k for p in pts)
            break
        if s >= plan.time_stop_date:
            if s != plan.time_stop_date:
                notes.append("time_stop_rolled")
            barrier, exit_raw, exit_date = "time_stop", b.close, s
            points.append(b.close * k)
            if not fill_session:
                points.extend((b.low * k, b.high * k))
            break
        points.append(b.close * k) if fill_session else points.extend((b.low * k, b.high * k, b.close * k))

    if exit_raw is not None:
        events.append(Event(barrier, exit_date, exit_raw))
        status = "closed"
    elif expired:
        status = "expired_unfilled"
    else:
        status = "open" if fill_raw is not None else "pending"

    kw: dict = {}
    if fill_raw is not None:
        kw.update(fill_date=fill_date, fill_price=fill_raw)
        mfe = max(max(points) - fill_plan, Decimal(0)) / fill_plan * HUNDRED
        mae = min(min(points) - fill_plan, Decimal(0)) / fill_plan * HUNDRED
        kw.update(mfe_pct=mfe, mae_pct=mae)
        end = exit_date if exit_raw is not None else last
        b0, b1 = bench.get(fill_date), bench.get(end)
        bret = None
        if b0 is not None and b1 is not None:
            bret = (b1.close - b0.open) / b0.open * HUNDRED
            kw["benchmark_return_pct"] = bret
        else:
            notes.append("benchmark_incomplete")
        if exit_raw is not None:
            exit_plan = exit_raw * f(exit_date)
            ret = (exit_plan - fill_plan) / fill_plan * HUNDRED
            risk = fill_plan - plan.stop_price
            kw.update(exit_date=exit_date, exit_price=exit_raw, barrier=barrier, realized_return_pct=ret,
                      r_multiple=(exit_plan - fill_plan) / risk if risk > 0 else None,
                      excess_pct=(ret - bret) if bret is not None else None)
        else:
            kw["unrealized_return_pct"] = (bars[last].close * f(last) - fill_plan) / fill_plan * HUNDRED
    return HubOutcome(rule_version=RULE_VERSION, status=status, complete=complete, events=tuple(events),
                      last_session=last, notes=tuple(notes), **kw)


def grade_idea(*, bars, benchmark_bars, sessions, first_session: date, plan_date: date, splits=(),
               horizons=(5, 10, 15)) -> tuple:
    """Fixed-horizon excess return of an idea (with or without a plan), H11. Returns the Grades of the reached horizons."""
    if any(int(h) < 1 for h in horizons):
        raise LabellingError("horizons are session counts >= 1")
    with localcontext(CTX):
        bm, bb = _bar_map(bars), _bar_map(benchmark_bars)
        f = _factor_fn(splits, plan_date)
        sess = _sessions(sessions, first_session)
        out = []
        for h in sorted(set(int(x) for x in horizons)):
            if len(sess) < h:
                continue
            win = sess[:h]
            if any(d not in bm or d not in bb for d in win):
                continue
            a, z = win[0], win[-1]
            s0, s1 = bm[a].open * f(a), bm[z].close * f(z)
            sret = (s1 - s0) / s0 * HUNDRED
            bret = (bb[z].close - bb[a].open) / bb[a].open * HUNDRED
            out.append(Grade(h, z, sret, bret, sret - bret))
        return tuple(out)
