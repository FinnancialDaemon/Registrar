"""The shadow simulator and labeller (docs/registrar.md sections 6a and 7), pure.

simulate(bars, plan, rule, ...) -> Outcome. Choices made where registrar.md is silent or ambiguous
(each also flagged in the report that accompanied this build):
 A1 `touch` conditions are inclusive (high >= L, low <= L); `close_*` are inclusive too (close >= L / <= L).
 A2 Several entry price conditions in one session: fill = the condition whose fill is FURTHEST from the open
    ("reached last" on a straight path from the open); gapped levels fill at the open (distance 0).
    Opposite-side price conditions in one session add the note `mixed_side_entry`.
 A3 Same-session entry on an intraday level: barriers see only the path {fill, close} of the entry session
    (the daily bar cannot say what happened before the fill). Fills at the open use the whole bar.
 A4 Barrier precedence per session: stop, then any exit, then target, even when the stop is a `close_*`
    (it fills next open) and the target was touched intraday earlier that day.
 A5 Slippage (bps, against the direction) applies to entry AND exit fills; commission per order, two orders.
 A6 `pct_move_* from entry` uses the market entry fill price (before slippage).
 A7 The label uses the market entry fill (before slippage and commission); the window ends at the close
    `window_sessions` sessions after the entry session (entry session = 0). Excess return uses the benchmark's
    open of the entry session as its start (the fill time inside the day is unknown) and its close at the end date.
 A8 MFE/MAE cover the holding period (entry to exit; to the last bar while open) on the path points of
    A3 and, on an exit session, {open, exit price} for level and gap exits, {open} for exits at the next open,
    the whole bar for exits at the close. MAE is <= 0. Sessions count from the entry session (0).
 A9 `first_session` (the first eligible session date after frozen_at) is an input, not computed here.
 A10 `delisted=True` means no bars will ever follow the last one: an open position exits at that close
    (barrier `delisted`), an unfilled entry is `not_triggered`, and a label whose window runs past the data
    uses the last close (note `delisted_label`). `delisted=False` and too few bars means `pending`/`open`.
 A11 A close_* barrier hit on the time-barrier session exits at that session's close (barrier `time`).
 A12 Splits convert post-ex-date bars to filing-time terms (price * cumulative ratio); returns are unchanged.
 A13 Benchmark bars are used as given (no split handling).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Context, Decimal, localcontext

from .model import Bar, Fill, LabellingError, Outcome, Rule, Split, Success, D

CTX = Context(prec=40)
LEVEL = ("price_above", "price_below", "close_above", "close_below")
PCT = ("pct_move_up", "pct_move_down")
HUNDRED = Decimal(100)
BPS = Decimal(10000)


def simulate(*, bars, plan: dict, rule: Rule, direction: str, first_session: date, ref_price,
             success: Success, horizon_sessions: int | None = None, benchmark_bars=(), splits=(),
             delisted: bool = False, bars_asof: str | None = None) -> Outcome:
    if direction not in ("long", "short"):
        raise LabellingError("direction must be long or short")
    if success.metric not in ("return", "excess_return"):
        raise LabellingError("success.metric must be return or excess_return")
    if rule.notional <= 0 or rule.slippage_bps < 0 or rule.commission_per_order < 0:
        raise LabellingError("rule: notional must be > 0, slippage_bps and commission_per_order >= 0")
    if success.window_sessions < 0 or any(int(k) < 0 for k in rule.track_sessions):
        raise LabellingError("success.window_sessions and rule.track_sessions must be >= 0")
    if any(D(s.ratio) <= 0 for s in splits):
        raise LabellingError("split ratio must be > 0")
    with localcontext(CTX):
        return _run(bars, plan, rule, direction, first_session, ref_price, success, horizon_sessions,
                    benchmark_bars, splits, delisted, bars_asof)


# ---------------------------------------------------------------- conditions

def _cond(c, *, entry=False):
    if not isinstance(c, dict):
        raise LabellingError(f"condition must be an object: {c!r}")
    t = c.get("type")
    if t in LEVEL:
        if set(c) != {"type", "level"} or D(c["level"]) <= 0:
            raise LabellingError(f"bad condition {c!r}")
        return (t, D(c["level"]), None, None)
    if t in PCT:
        if set(c) != {"type", "pct", "from"} or D(c["pct"]) <= 0 or c["from"] not in ("entry", "last_close"):
            raise LabellingError(f"bad condition {c!r}")
        if entry and c["from"] == "entry":
            raise LabellingError("an entry condition cannot be pct_move from entry")
        return (t, None, D(c["pct"]), c["from"])
    raise LabellingError(f"unknown condition type {t!r}")


def _eval(cond, b: Bar, ref, entry_px):
    """-> (hit, fill or None, next_open). Fill None with next_open True for close_* conditions."""
    t, level, pct, frm = cond
    if t in PCT:
        base = ref if frm == "last_close" else entry_px
        if base is None:
            raise LabellingError("pct_move from last_close needs ref_price")
        level = base * (1 + pct / HUNDRED) if t == "pct_move_up" else base * (1 - pct / HUNDRED)
        t = "price_above" if t == "pct_move_up" else "price_below"
    if t == "price_above":
        return (b.high >= level, b.open if b.open >= level else level, False)
    if t == "price_below":
        return (b.low <= level, b.open if b.open <= level else level, False)
    if t == "close_above":
        return (b.close >= level, None, True)
    return (b.close <= level, None, True)


def _is_close(cond):
    return cond[0] in ("close_above", "close_below")


def _pick(hits, b):
    """Furthest-from-open fill among (fill,cond) pairs; first in list order on a tie (A2)."""
    return max(hits, key=lambda h: abs(h[0] - b.open))


# ---------------------------------------------------------------- main

def _run(bars, plan, rule, direction, first_session, ref_price, success, horizon, bench_bars, splits, delisted, asof):
    side = Decimal(1) if direction == "long" else Decimal(-1)
    ref = D(ref_price) if ref_price is not None else None
    entry_c = [_cond(c, entry=True) for c in plan["entry"]]
    exit_c = [_cond(c) for c in plan.get("exit", [])]
    # stop and target are optional (an excess_return thesis may carry neither): absent means no such barrier
    stop_c = _cond(plan["stop"]) if plan.get("stop") is not None else None
    target_c = _cond(plan["target"]) if plan.get("target") is not None else None
    window, max_days = int(plan["entry_window_sessions"]), int(plan["max_holding_days"])
    if window < 1 or max_days < 1:
        raise LabellingError("entry_window_sessions and max_holding_days must be >= 1")

    def out(status, label, **kw):
        return Outcome(rule_version=rule.rule_version, adjustment=rule.adjustment, bars_asof=asof,
                       direction=direction, status=status, label=label, notes=tuple(notes), **kw)

    notes: list[str] = []
    bs = sorted(bars, key=lambda x: x.date)
    if len({b.date for b in bs}) != len(bs):
        raise LabellingError("duplicate bar dates")
    sess = [_adjust(b, first_session, splits) for b in bs if b.date >= first_session]
    n = len(sess)
    if n == 0:
        return out("no_data", "no_data")

    # ---- entry
    e_idx = fill_px = None
    e_reason = None
    pending = False
    for i in range(min(window, n)):
        b = sess[i]
        ev = [_eval(c, b, ref, None) for c in entry_c]
        if not all(h for h, _, _ in ev):
            continue
        if any(_is_close(c) for c in entry_c):
            if i + 1 < n:
                e_idx, fill_px, e_reason = i + 1, sess[i + 1].open, "next_open"
            elif not delisted:
                pending = True
            break
        fills = [f for _, f, _ in ev]
        sides = {c[0] for c in entry_c if c[0] in ("price_above", "price_below")}
        if len(sides) > 1:
            notes.append("mixed_side_entry")
        fill_px = max(fills, key=lambda f: abs(f - b.open))
        e_idx, e_reason = i, ("open" if fill_px == b.open else "level")
        break
    if e_idx is None:
        if pending or (n < window and not delisted):
            return out("pending", "pending")
        if delisted and n < window:
            notes.append("delisted_before_entry")
        return out("not_triggered", "not_triggered")

    entry_bar = sess[e_idx]
    slip = rule.slippage_bps / BPS
    entry_net = fill_px * (1 + side * slip)
    qty = rule.notional / entry_net

    # ---- barriers
    eff = {}

    def eff_bar(j):
        if j == e_idx and fill_px != entry_bar.open:     # A3
            return Bar(entry_bar.date, fill_px, max(fill_px, entry_bar.close), min(fill_px, entry_bar.close), entry_bar.close)
        return sess[j]

    time_date = entry_bar.date + timedelta(days=max_days)
    exit_idx = exit_px = barrier = exit_mode = None
    for j in range(e_idx, n):
        b = eff_bar(j)
        is_last_time = sess[j].date == time_date or (j + 1 < n and sess[j + 1].date > time_date)
        hit = _barrier(stop_c, exit_c, target_c, b, fill_px, ref)
        if hit is not None:
            name, px, nxt = hit
            if nxt:
                if is_last_time:                                   # A11
                    exit_idx, exit_px, barrier, exit_mode = j, b.close, "time", "close"
                elif j + 1 < n:
                    exit_idx, exit_px, barrier, exit_mode = j + 1, sess[j + 1].open, name, "open"
                elif delisted:
                    exit_idx, exit_px, barrier, exit_mode = j, b.close, "delisted", "close"
                else:
                    notes.append("exit_pending_next_open")
                    break
            else:
                exit_idx, exit_px, barrier = j, px, name
                exit_mode = "open" if px == b.open else "level"
            break
        if is_last_time:
            exit_idx, exit_px, barrier, exit_mode = j, b.close, "time", "close"
            break
        if j == n - 1 and delisted:
            exit_idx, exit_px, barrier, exit_mode = j, b.close, "delisted", "close"
            break
    last = exit_idx if exit_idx is not None else n - 1

    # ---- excursions (A8)
    mfe = mae = Decimal(0)
    mfe_s = mae_s = 0
    for j in range(e_idx, last + 1):
        b = eff_bar(j)
        if j == last and exit_idx is not None and exit_mode != "close":
            if exit_mode == "open":
                ph = pl = b.open
            else:
                ph, pl = max(b.open, exit_px), min(b.open, exit_px)
        else:
            ph, pl = b.high, b.low
        fav, adv = (ph, pl) if side > 0 else (pl, ph)
        f = side * (fav - fill_px) / fill_px * HUNDRED
        a = side * (adv - fill_px) / fill_px * HUNDRED
        if f > mfe:
            mfe, mfe_s = f, j - e_idx
        if a < mae:
            mae, mae_s = a, j - e_idx

    # ---- label (A7) and tracking
    bench = {b.date: b for b in bench_bars}
    open_b = bench.get(entry_bar.date)

    def bench_ret(j):
        e = bench.get(sess[j].date)
        if open_b is None or e is None:
            return None
        return (e.close - open_b.open) / open_b.open * HUNDRED

    def ret_at(j):
        return side * (sess[j].close - fill_px) / fill_px * HUNDRED

    end = e_idx + success.window_sessions
    label, mval = None, None
    if end >= n:
        if delisted:
            end = n - 1
            notes.append("delisted_label")
        else:
            label = "pending"
    if label is None:
        mval = ret_at(end)
        if success.metric == "excess_return":
            br = bench_ret(end)
            if br is None:
                label, mval = "no_data", None
            else:
                mval = mval - side * br     # a short wins when its benchmark rises less than the stock falls
        if label is None:
            label = "hit" if mval >= success.threshold_pct else "miss"

    ks = sorted({int(k) for k in rule.track_sessions} | {success.window_sessions} | ({horizon} if horizon else set()))
    tracking = []
    for k in ks:
        j = e_idx + k
        if j >= n:
            tracking.append({"session": k, "date": None, "close": None, "ret_pct": None, "bench_ret_pct": None, "excess_pct": None})
            continue
        r, br = ret_at(j), bench_ret(j)
        tracking.append({"session": k, "date": sess[j].date.isoformat(), "close": _s(sess[j].close), "ret_pct": _s(r),
                         "bench_ret_pct": _s(br), "excess_pct": _s(None if br is None else r - side * br)})

    e_fill = Fill(entry_bar.date, fill_px, entry_net, e_reason, e_idx)
    kw = dict(entry=e_fill, quantity=qty, mfe_pct=mfe, mfe_session=mfe_s, mae_pct=mae, mae_session=mae_s,
              metric_value=mval, tracking=tuple(tracking))
    if exit_idx is None:
        return out("open", label, **kw)
    exit_net = exit_px * (1 - side * slip)
    gross = side * (exit_net - entry_net) / entry_net * HUNDRED
    net = (side * (exit_net - entry_net) * qty - 2 * rule.commission_per_order) / rule.notional * HUNDRED
    x_fill = Fill(sess[exit_idx].date, exit_px, exit_net, barrier, exit_idx)
    return out("closed", label, exit=x_fill, gross_ret_pct=gross, trade_ret_pct=net, barrier=barrier, **kw)


def _s(x):
    from .model import q6
    return q6(x)


def _adjust(b: Bar, first_session: date, splits) -> Bar:
    f = Decimal(1)
    for s in splits:
        if first_session <= s.ex_date <= b.date:
            f *= D(s.ratio)
    if f == 1:
        return b
    return Bar(b.date, b.open * f, b.high * f, b.low * f, b.close * f)


def _barrier(stop_c, exit_c, target_c, b: Bar, entry_px, ref):
    """First barrier hit in this bar by the precedence stop, exit, target (A4) -> (name, px, next_open) or None."""
    if stop_c is not None:
        h, f, nxt = _eval(stop_c, b, ref, entry_px)
        if h:
            return ("stop", f, nxt)
    ev = [_eval(c, b, ref, entry_px) for c in exit_c]
    hits = [e for e in ev if e[0]]
    if hits:
        now = [e[1] for e in hits if not e[2]]
        if now:                                      # earliest on the path = nearest to the open
            return ("exit", min(now, key=lambda p: abs(p - b.open)), False)
        return ("exit", None, True)
    if target_c is not None:
        h, f, nxt = _eval(target_c, b, ref, entry_px)
        if h:
            return ("target", f, nxt)
    return None
