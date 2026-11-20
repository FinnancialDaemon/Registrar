"""Golden cases for labelling.simulate. Every expected number is computed by hand in the comments.

Rule values below are test inputs: example, not a recommendation.
"""
from datetime import date
from decimal import Decimal

import pytest

from labelling import LabellingError, Rule, Split, Success, bar, simulate

D = Decimal
FIRST = date(2026, 3, 2)   # Monday
DATES = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06",
         "2026-03-09", "2026-03-10", "2026-03-11"]  # Mon..Fri, Mon..Wed


def rule(slip="0", comm="0", notional="1000"):
    return Rule("rv-test", D(slip), D(comm), D(notional), (1, 5, 20, 60), "as_traded")


def mk(rows, start=0):
    return [bar(DATES[start + i], *r) for i, r in enumerate(rows)]


def plan(entry, stop, target, window=5, days=30, exit=None):
    p = {"entry": entry, "stop": stop, "target": target, "entry_window_sessions": window, "max_holding_days": days}
    if exit is not None:
        p["exit"] = exit
    return p


def run(rows, p, direction="long", rl=None, ok=("return", "5", 2), ref=100, **kw):
    return simulate(bars=mk(rows) if rows and not hasattr(rows[0], "date") else rows, plan=p, rule=rl or rule(),
                    direction=direction, first_session=FIRST, ref_price=ref,
                    success=Success(ok[0], D(ok[1]), ok[2]), **kw)


def pa(l): return {"type": "price_above", "level": l}
def pb(l): return {"type": "price_below", "level": l}
def ca(l): return {"type": "close_above", "level": l}
def cb(l): return {"type": "close_below", "level": l}
def up(p, f): return {"type": "pct_move_up", "pct": p, "from": f}
def dn(p, f): return {"type": "pct_move_down", "pct": p, "from": f}


FAR_STOP, FAR_TGT = pb(50), pa(500)

# ------------------------------------------------------------------ case 1: touch entry, target, label, MFE/MAE, tracking
#   d1 o100 h101 l99  c100   entry price_above 102: high 101 < 102, no.
#   d2 o101 h103 l100 c102.5 high 103 >= 102, open 101 < 102 -> fills at the level 102 (intraday).
#   d3 o102 h104 l101 c103
#   d4 o103 h111 l102 c110   target price_above 110: high 111 >= 110, open 103 < 110 -> exit 110.
#   trade ret = (110-102)/102 = 7.843137 %.  Entry-day path is {102 fill, 102.5 close} only.
#   MFE: d4 points {open 103, exit 110} -> (110-102)/102 = 7.843137 at session 2 (entry day = 0).
#   MAE: d3 low 101 -> (101-102)/102 = -0.980392 at session 1.
#   label return, window 2: end = entry idx 1 + 2 = d4 close 110 -> 7.843137 >= 5 -> hit.
#   tracking k=1: d3 close 103 -> 1/102 = 0.980392; k=2: 7.843137; k=5.. no bar yet.
CASE1 = [("100", "101", "99", "100"), ("101", "103", "100", "102.5"), ("102", "104", "101", "103"),
         ("103", "111", "102", "110")]


def test_touch_entry_target_label_excursions_tracking():
    o = run(CASE1, plan([pa(102)], pb(98), pa(110)))
    assert (o.status, o.label, o.barrier) == ("closed", "hit", "target")
    assert (o.entry.price, o.entry.reason, o.entry.date) == (D(102), "level", date(2026, 3, 3))
    assert (o.exit.price, o.exit.date) == (D(110), date(2026, 3, 5))
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("7.843137")
    assert o.mfe_pct.quantize(D("0.000001")) == D("7.843137") and o.mfe_session == 2
    assert o.mae_pct.quantize(D("0.000001")) == D("-0.980392") and o.mae_session == 1
    assert o.metric_value.quantize(D("0.000001")) == D("7.843137")
    t = {x["session"]: x for x in o.tracking}
    assert t[1]["ret_pct"] == "0.980392" and t[2]["ret_pct"] == "7.843137" and t[5]["ret_pct"] is None
    assert t[1]["bench_ret_pct"] is None


def test_label_miss_when_threshold_higher():
    o = run(CASE1, plan([pa(102)], pb(98), pa(110)), ok=("return", "8", 2))
    assert o.label == "miss"            # 7.843137 < 8


def test_excess_return_label_uses_benchmark():
    # benchmark: open of the entry day (d2) 400, close of d4 404 -> +1 %. excess = 7.843137 - 1 = 6.843137
    bench = [bar("2026-03-03", 400, 401, 399, 400), bar("2026-03-04", 400, 402, 399, 401), bar("2026-03-05", 401, 405, 400, 404)]
    o = run(CASE1, plan([pa(102)], pb(98), pa(110)), ok=("excess_return", "6.8", 2), benchmark_bars=bench)
    assert o.label == "hit" and o.metric_value.quantize(D("0.000001")) == D("6.843137")
    t = {x["session"]: x for x in o.tracking}
    assert t[1]["bench_ret_pct"] == "0.250000"      # d3 close 401 vs 400 -> 0.25 %
    assert t[1]["excess_pct"] == "0.730392"          # 0.980392 - 0.25
    o2 = run(CASE1, plan([pa(102)], pb(98), pa(110)), ok=("excess_return", "6.9", 2), benchmark_bars=bench)
    assert o2.label == "miss"


def test_excess_return_without_benchmark_is_no_data_label():
    o = run(CASE1, plan([pa(102)], pb(98), pa(110)), ok=("excess_return", "1", 2))
    assert o.label == "no_data" and o.status == "closed"


# ------------------------------------------------------------------ entry condition types
def test_price_below_entry_gap_fills_at_open():
    #   d1 o97 h99 l96 c98: price_below 98, open 97 <= 98 -> gap, fill at the open 97.
    #   d2 o98 h111 l97 c110: target price_above 110 touched, fill 110 -> (110-97)/97 = 13.402062 %.
    o = run([("97", "99", "96", "98"), ("98", "111", "97", "110")], plan([pb(98)], pb(80), pa(110)))
    assert o.entry.price == D(97) and o.entry.reason == "open" and o.barrier == "target"
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("13.402062")


def test_close_above_entry_fills_next_open():
    #   d1 o100 h107 l99 c106: close 106 >= 105 -> trigger; the fill is d2's open 107 (session 1).
    #   d2 o107 h109 l106 c108; d3 o108 h120 l107 c119: target price_above 120? high 120 -> exit 120.
    #   ret = (120-107)/107 = 12.149533 %
    o = run([("100", "107", "99", "106"), ("107", "109", "106", "108"), ("108", "120", "107", "119")],
            plan([ca(105)], pb(90), pa(120)))
    assert o.entry.reason == "next_open" and o.entry.price == D(107) and o.entry.date == date(2026, 3, 3)
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("12.149533")


def test_close_below_entry_short_next_open():
    #   short: entry close_below 95; d1 c94 -> fill d2 open 93. stop price_above 99, target price_below 90.
    #   d2 o93 h94 l89 c90: target touched, open 93 > 90 -> fill 90. ret = (93-90)/93 = 3.225806 %
    o = run([("96", "97", "93", "94"), ("93", "94", "89", "90")], plan([cb(95)], pa(99), pb(90)), "short")
    assert o.entry.price == D(93) and o.barrier == "target"
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("3.225806")


def test_pct_move_up_from_last_close_entry():
    #   ref 100, +3 % -> level 103. d1 o100 h104 l99 c103.5 -> touched, fill 103.
    #   d2 o104 h106 l103 c105 ; stop pct_move_down 5 from entry -> 103*0.95 = 97.85 not touched;
    #   target pct_move_up 4 from entry -> 103*1.04 = 107.12; d3 o105 h108 l104 c107 -> fill 107.12.
    #   ret = 4.000000 %
    o = run([("100", "104", "99", "103.5"), ("104", "106", "103", "105"), ("105", "108", "104", "107")],
            plan([up(3, "last_close")], dn(5, "entry"), up(4, "entry")))
    assert o.entry.price == D(103) and o.exit.price == D("107.12")
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("4.000000")


def test_pct_move_down_from_last_close_entry():
    #   ref 100, -3 % -> level 97. d1 o99 h100 l96 c98 -> touched, fill 97.
    o = run([("99", "100", "96", "98"), ("98", "99", "97", "98")], plan([dn(3, "last_close")], pb(50), pa(500)))
    assert o.entry.price == D(97) and o.entry.reason == "level"


def test_two_entry_conditions_same_session_fill_at_last_level():
    #   price_above 101 and price_above 103; d1 o100 h104 l99 c103.5: both touched; fills 101 and 103;
    #   furthest from the open (100) is 103 -> entry 103.
    o = run([("100", "104", "99", "103.5"), ("103", "104", "102", "103")], plan([pa(101), pa(103)], FAR_STOP, FAR_TGT))
    assert o.entry.price == D(103) and "mixed_side_entry" not in o.notes


def test_entry_conditions_do_not_latch_across_sessions():
    #   A = price_above 101 (d1 only: h101.5), B = price_below 99 (d2 only: l98.5). Never both in one session.
    #   window 2 -> not_triggered; mixed sides are only noted when both hold in the same session.
    o = run([("100", "101.5", "99.5", "100"), ("100", "100.5", "98.5", "99")], plan([pa(101), pb(99)], FAR_STOP, FAR_TGT, window=2))
    assert (o.status, o.label, o.entry) == ("not_triggered", "not_triggered", None)


def test_mixed_side_entry_same_session_noted():
    #   d1 o100 h102 l98 c100: A price_above 101 (fill 101, distance 1), B price_below 99 (fill 99, distance 1);
    #   tie in distance -> first in list order (A, 101). Note mixed_side_entry.
    o = run([("100", "102", "98", "100"), ("100", "101", "99", "100")], plan([pa(101), pb(99)], FAR_STOP, FAR_TGT))
    assert o.entry.price == D(101) and "mixed_side_entry" in o.notes


def test_entry_window_expiry_is_not_triggered():
    # window 2: d1 and d2 never reach 120, d3 would (h121) but is outside the window.
    rows = [("100", "101", "99", "100"), ("100", "101", "99", "100"), ("100", "121", "99", "120")]
    o = run(rows, plan([pa(120)], FAR_STOP, FAR_TGT, window=2))
    assert o.status == "not_triggered" and o.label == "not_triggered"


def test_entry_pending_when_not_enough_bars():
    o = run([("100", "101", "99", "100")], plan([pa(120)], FAR_STOP, FAR_TGT, window=3))
    assert (o.status, o.label) == ("pending", "pending")


def test_entry_close_trigger_on_last_bar_is_pending_unless_delisted():
    rows = [("100", "107", "99", "106")]
    assert run(rows, plan([ca(105)], FAR_STOP, FAR_TGT)).status == "pending"
    assert run(rows, plan([ca(105)], FAR_STOP, FAR_TGT), delisted=True).status == "not_triggered"


def test_no_data():
    assert run([], plan([pa(1)], FAR_STOP, FAR_TGT)).label == "no_data"
    old = [bar("2026-02-27", 100, 101, 99, 100)]           # only bars before first_session
    o = run(old, plan([pa(1)], FAR_STOP, FAR_TGT))
    assert (o.status, o.label) == ("no_data", "no_data")


# ------------------------------------------------------------------ barriers
def test_gap_through_stop_fills_at_open():
    #   entry price_above 100 on d1 (o99 h101 -> fill 100). d2 o97 h98 l96 c97: stop price_below 98, open 97 <= 98 ->
    #   gap, exit at the open 97. ret = (97-100)/100 = -3 %.
    o = run([("99", "101", "99", "100.5"), ("97", "98", "96", "97")], plan([pa(100)], pb(98), pa(120)))
    assert o.barrier == "stop" and o.exit.price == D(97)
    assert o.trade_ret_pct == D("-3")
    # MAE on a gap exit = {open} only: (97-100)/100 = -3 at session 1
    assert o.mae_pct == D("-3") and o.mae_session == 1


def test_gap_through_target_fills_at_open():
    #   d2 o112: target price_above 110, open 112 >= 110 -> exit 112, ret +12 %. MFE 12 %.
    o = run([("99", "101", "99", "100.5"), ("112", "115", "111", "114")], plan([pa(100)], pb(90), pa(110)))
    assert o.exit.price == D(112) and o.trade_ret_pct == D("12") and o.mfe_pct == D("12")


def test_stop_and_target_in_same_bar_stop_wins():
    #   entry 100 (d1). d2 o100 h111 l97 c105: stop price_below 98 (touched, open 100 > 98 -> level 98) and target
    #   110 (touched). Pessimistic: stop. ret = (98-100)/100 = -2 %.
    o = run([("99", "101", "99", "100.5"), ("100", "111", "97", "105")], plan([pa(100)], pb(98), pa(110)))
    assert o.barrier == "stop" and o.trade_ret_pct == D("-2")


def test_exit_condition_beats_target_but_not_stop():
    #   exit price_below 99 / target price_above 110 / stop price_below 90. d2 o100 h111 l98 c105:
    #   exit touched (level 99) and target touched -> exit (order stop, exit, target). ret -1 %.
    rows = [("99", "101", "99", "100.5"), ("100", "111", "98", "105")]
    o = run(rows, plan([pa(100)], pb(90), pa(110), exit=[pb(99)]))
    assert o.barrier == "exit" and o.exit.price == D(99) and o.trade_ret_pct == D("-1")
    # stop 99 and exit 99.5 both touched in the same bar: stop first -> fill 99
    o2 = run(rows, plan([pa(100)], pb(99), pa(110), exit=[pb("99.5")]))
    assert o2.barrier == "stop" and o2.exit.price == D(99)


def test_close_stop_fills_next_open():
    #   entry 100 (d1). d2 o99 h100 l96 c97: stop close_below 98: close 97 <= 98 -> exit d3 open 95. (95-100)/100 = -5 %.
    #   (a price_below stop would have filled at 98 on d2 itself.)
    o = run([("99", "101", "99", "100.5"), ("99", "100", "96", "97"), ("95", "96", "94", "95")],
            plan([pa(100)], cb(98), pa(120)))
    assert o.barrier == "stop" and o.exit.price == D(95) and o.exit.date == date(2026, 3, 4)
    assert o.trade_ret_pct == D("-5")


def test_close_target_fills_next_open_and_stop_precedence_over_it():
    #   target close_above 108: d2 c109 -> exit d3 open 110: (110-100)/100 = +10 %.
    rows = [("99", "101", "99", "100.5"), ("100", "110", "99", "109"), ("110", "111", "109", "110")]
    o = run(rows, plan([pa(100)], pb(50), ca(108)))
    assert o.barrier == "target" and o.exit.price == D(110) and o.trade_ret_pct == D("10")


def test_pct_from_entry_uses_entry_fill():
    #   long entry 102 (CASE1). stop pct_move_down 5 from entry -> 96.9; target pct_move_up 10 -> 112.2.
    #   d4 o103 h111 -> 111 < 112.2: not hit. Extend d5 o111 h113 l110 c112: high 113 >= 112.2, open 111 < 112.2 -> 112.2.
    #   ret = (112.2-102)/102 = 10 %.
    rows = CASE1 + [("111", "113", "110", "112")]
    o = run(rows, plan([pa(102)], dn(5, "entry"), up(10, "entry")))
    assert o.exit.price == D("112.2") and o.trade_ret_pct.quantize(D("0.000001")) == D("10.000000")


def test_pct_from_last_close_barrier():
    #   stop pct_move_down 6 from last_close (ref 100) -> 94 regardless of the entry price. d2 l93 o97 -> level 94.
    o = run([("99", "101", "99", "100.5"), ("97", "98", "93", "95")], plan([pa(100)], dn(6, "last_close"), pa(500)))
    assert o.exit.price == D(94)


def test_short_side_stop():
    #   short entry price_below 100: d1 o101 h102 l99 c100.5 -> fill 100 (level). d2 o99 h106 l98 c104:
    #   stop price_above 105 touched, open 99 < 105 -> 105. ret = -(105-100)/100 = -5 %.
    o = run([("101", "102", "99", "100.5"), ("99", "106", "98", "104")], plan([pb(100)], pa(105), pb(90)), "short")
    assert o.barrier == "stop" and o.exit.price == D(105) and o.trade_ret_pct == D("-5")


def test_short_side_target_excursions_and_label():
    #   same entry (100). d2 o99 h100 l89 c90: target price_below 90 touched -> 90. ret +10 %.
    #   MFE: d2 path {99, 90} -> lowest 90 -> (100-90)/100 = 10 % at session 1.
    #   MAE: entry-day path {100, 100.5}: highest 100.5 -> (100-100.5)/100 = -0.5 % at session 0.
    #   label return window 1: end = d2 close 90 -> short wins +10 >= 5 -> hit.
    o = run([("101", "102", "99", "100.5"), ("99", "100", "89", "90")], plan([pb(100)], pa(105), pb(90)), "short", ok=("return", "5", 1))
    assert o.trade_ret_pct == D("10") and o.mfe_pct == D("10") and o.mfe_session == 1
    assert o.mae_pct == D("-0.5") and o.mae_session == 0 and o.label == "hit"


def test_short_excess_return_label():
    #   short +10 % on the stock; benchmark d1 open 200 -> d2 close 190 = -5 %. short excess = 10 - (-1 * -5)... a short
    #   gains when the benchmark falls less: excess = side*(stock ret) - ... here stock -10 %, bench -5 %:
    #   short return +10, bench contribution side*bench = +5 -> excess = 10 - 5 = 5.
    bench = [bar("2026-03-02", 200, 201, 199, 200), bar("2026-03-03", 199, 200, 189, 190)]
    o = run([("101", "102", "99", "100.5"), ("99", "100", "89", "90")], plan([pb(100)], pa(105), pb(90)), "short",
            ok=("excess_return", "5", 1), benchmark_bars=bench)
    assert o.metric_value == D("5") and o.label == "hit"


# ------------------------------------------------------------------ time barrier, open, delisting, splits
TIME = [("100", "101", "99", "100"), ("100", "102", "99", "101"), ("101", "103", "100", "102"),
        ("102", "104", "101", "103"), ("103", "105", "102", "104"), ("104", "106", "103", "105")]


def test_time_barrier_calendar_days():
    #   entry d1 (Mon Mar 2) gap-fill at open 100 (price_above 99, open 100 >= 99). max_holding_days 5 -> Sat Mar 7:
    #   last session on or before = Fri Mar 6 (d5): exit at its close 104 -> +4 %.
    #   MFE: highs up to d5 105 -> 5 % at session 4. MAE: lows min 99 (d1, first) -> -1 % at session 0.
    o = run(TIME, plan([pa(99)], pb(50), pa(500), days=5))
    assert o.barrier == "time" and o.exit.date == date(2026, 3, 6) and o.exit.price == D(104)
    assert o.trade_ret_pct == D("4") and o.mfe_pct == D("5") and o.mfe_session == 4
    assert o.mae_pct == D("-1") and o.mae_session == 0


def test_time_barrier_not_reached_is_open():
    o = run(TIME[:4], plan([pa(99)], pb(50), pa(500), days=5))     # bars end Thu Mar 5; Mar 6 not yet known
    assert o.status == "open" and o.exit is None and o.trade_ret_pct is None
    assert o.label == "miss"       # window 2 -> d3 close 102: +2 % < 5


def test_split_mid_window_converted_to_filing_terms():
    #   same series as TIME but 2-for-1 with ex-date Mar 4 (d3): bars from d3 on are halved as traded.
    #   Converted by x2 they equal TIME exactly: exit 104 -> +4 %, MFE 5 %.
    half = TIME[:2] + [tuple(str(D(x) / 2) for x in r) for r in TIME[2:]]
    o = run(half, plan([pa(99)], pb(50), pa(500), days=5), splits=[Split(date(2026, 3, 4), D(2))])
    ref = run(TIME, plan([pa(99)], pb(50), pa(500), days=5))
    assert o.exit.price == D(104) and o.trade_ret_pct == D("4") and o.mfe_pct == D("5")
    assert o.to_dict() == ref.to_dict()
    # without the split info the halved bars look like a crash through the stop-free path: not equal
    assert run(half, plan([pa(99)], pb(50), pa(500), days=5)).trade_ret_pct != D("4")


def test_reverse_split_ratio_below_one():
    #   1-for-10 (ratio 0.1) ex Mar 3: bars from d2 are x10 as traded; x0.1 restores them.
    ten = TIME[:1] + [tuple(str(D(x) * 10) for x in r) for r in TIME[1:]]
    o = run(ten, plan([pa(99)], pb(50), pa(500), days=5), splits=[Split(date(2026, 3, 3), D("0.1"))])
    assert o.trade_ret_pct == D("4")


def test_split_before_first_session_is_ignored():
    o = run(TIME, plan([pa(99)], pb(50), pa(500), days=5), splits=[Split(date(2026, 1, 5), D(2))])
    assert o.trade_ret_pct == D("4")


def test_delisted_open_position_exits_at_last_close():
    #   bars end Wed Mar 4 (d3), delisted: exit d3 close 102, barrier delisted: +2 %. Label window 2 -> entry idx 0 + 2 =
    #   d3 close 102 exists -> +2 < 5 -> miss, no delisted_label note. Window 4 runs past the data -> last close, noted.
    o = run(TIME[:3], plan([pa(99)], pb(50), pa(500), days=30), delisted=True)
    assert o.barrier == "delisted" and o.exit.price == D(102) and o.trade_ret_pct == D("2") and o.label == "miss"
    o2 = run(TIME[:3], plan([pa(99)], pb(50), pa(500), days=30), delisted=True, ok=("return", "1", 4))
    assert o2.label == "hit" and "delisted_label" in o2.notes


def test_delisted_never_entered_is_not_triggered():
    o = run([("100", "101", "99", "100")], plan([pa(150)], FAR_STOP, FAR_TGT, window=5), delisted=True)
    assert o.status == "not_triggered" and "delisted_before_entry" in o.notes


# ------------------------------------------------------------------ costs
def test_slippage_and_commission_are_inputs():
    #   slippage 10 bps, commission 1 per order, notional 1000. Long entry 100 -> 100.1; exit target 110 -> 109.89.
    #   qty = 1000 / 100.1 = 9.990010. gross = 9.79 / 100.1 = 9.780220 %.
    #   net = (9.79 * 9.99000999.. - 2) / 1000 * 100 = (97.80220 - 2)/10 = 9.580220 %.
    o = run([("99", "101", "99", "100.5"), ("100", "111", "99", "110")], plan([pa(100)], pb(50), pa(110)),
            rl=rule(slip="10", comm="1"), ok=("return", "5", 1))
    assert o.entry.price_net == D("100.1") and o.exit.price_net == D("109.89")
    assert o.quantity.quantize(D("0.000001")) == D("9.990010")
    assert o.gross_ret_pct.quantize(D("0.000001")) == D("9.780220")
    assert o.trade_ret_pct.quantize(D("0.000001")) == D("9.580220")
    # label is the market claim: 10 % from the market fill 100, no costs
    assert o.metric_value == D("10")


def test_short_slippage_goes_against_the_direction():
    #   short entry 100 sells lower: 99.9; exit target 90 buys higher: 90.09. gross = (99.9-90.09)/99.9 = 9.819820 %.
    o = run([("101", "102", "99", "100.5"), ("99", "100", "89", "90")], plan([pb(100)], pa(105), pb(90)), "short",
            rl=rule(slip="10"))
    assert o.entry.price_net == D("99.9") and o.exit.price_net == D("90.09")
    assert o.gross_ret_pct.quantize(D("0.000001")) == D("9.819820")


# ------------------------------------------------------------------ determinism, stamps, validation
def test_deterministic_byte_identical_and_stamped():
    a = run(CASE1, plan([pa(102)], pb(98), pa(110)), rl=rule("5", "0.5"), bars_asof="2026-03-06T21:00:00Z")
    b = run(mk(CASE1), plan([pa(102)], pb(98), pa(110)), rl=rule("5", "0.5"), bars_asof="2026-03-06T21:00:00Z")
    assert a.to_json() == b.to_json()
    assert '"rule_version":"rv-test"' in a.to_json() and '"adjustment":"as_traded"' in a.to_json()
    assert '"bars_asof":"2026-03-06T21:00:00Z"' in a.to_json()


def test_float_and_decimal_plan_numbers_agree():
    p1 = plan([{"type": "price_above", "level": 102.5}], pb(98), pa(110))
    p2 = plan([{"type": "price_above", "level": D("102.5")}], pb(98), pa(110))
    assert run(CASE1, p1).to_json() == run(CASE1, p2).to_json()


@pytest.mark.parametrize("bad", [
    {"type": "market_next_open"}, {"type": "price_above"}, {"type": "price_above", "level": 0},
    {"type": "pct_move_up", "pct": 1, "from": "entry"},   # not allowed inside an entry list
    {"type": "close_above", "level": 1, "x": 2},
])
def test_malformed_entry_condition_raises(bad):
    with pytest.raises(LabellingError):
        run(CASE1, plan([bad], pb(98), pa(110)))


def test_bad_bar_raises():
    with pytest.raises(LabellingError):
        bar("2026-03-02", 100, 99, 98, 100)


# ------------------------------------------------------------------ optional stop and target (excess_return theses)
def noplan(entry, stop=None, target=None, window=5, days=30):
    p = {"entry": entry, "entry_window_sessions": window, "max_holding_days": days}
    if stop is not None:
        p["stop"] = stop
    if target is not None:
        p["target"] = target
    return p


# d1 o100 h101 l99 c100; entry price_above 100: open 100 touches -> fill 100.
# d2 o90 h91 l50 c60   (would hit any stop 95 / and a far low) ; d3 o120 h200 l119 c150 (would hit target 110)
# d4 o150 h150 l150 c150, max_holding_days=4 calendar: entry d1 2026-03-02 -> time date 2026-03-06 (d5).
OPT = [("100", "101", "99", "100"), ("90", "91", "50", "60"), ("120", "200", "119", "150"), ("150", "150", "150", "150"),
       ("140", "141", "139", "140")]


def test_no_stop_no_target_holds_to_time_barrier():
    #   entry fill 100 (open touch). No barrier: held to d5 (2026-03-06) close 140 -> long ret +40 %. Window 2: d3 close 150 -> 50 %.
    o = run(OPT, noplan([pa(100)], days=4), ok=("return", "5", 2))
    assert o.status == "closed" and o.barrier == "time" and o.exit.price == D(140) and o.exit.date == date(2026, 3, 6)
    assert o.trade_ret_pct == D(40) and o.label == "hit" and o.metric_value == D(50)


def test_no_stop_no_target_short():
    #   short from 100, exit d5 close 140: -40 %; label window 2 value -50 % -> miss.
    o = run(OPT, noplan([pa(100)], days=4), direction="short")
    assert o.barrier == "time" and o.trade_ret_pct == D(-40) and o.label == "miss" and o.metric_value == D(-50)


def test_only_stop_present_is_used():
    #   stop price_below 95: d2 open 90 gaps through -> fills at open 90 -> -10 %.
    o = run(OPT, noplan([pa(100)], stop=pb(95), days=4))
    assert o.barrier == "stop" and o.exit.price == D(90) and o.trade_ret_pct == D(-10)


def test_only_target_present_is_used():
    #   target price_above 110: d2 high 91 no; d3 open 120 gaps -> fills at open 120 -> +20 %. The d2 low 50 is ignored (no stop).
    o = run(OPT, noplan([pa(100)], target=pa(110), days=4))
    assert o.barrier == "target" and o.exit.price == D(120) and o.trade_ret_pct == D(20)


def test_no_stop_no_target_excess_return_label_uses_benchmark():
    #   benchmark flat 100, d3 (the window end) close 110: bench ret = (110-100)/100 = 10 %. Stock window 2 (d3 close 150) = +50 % -> excess 40 %.
    bench = [bar(d, "100", "110", "100", "110") if d == DATES[2] else bar(d, "100", "100", "100", "100") for d in DATES[:5]]
    o = run(OPT, noplan([pa(100)], days=4), ok=("excess_return", "5", 2), benchmark_bars=bench)
    assert o.metric_value == D(40) and o.label == "hit"


def test_plans_with_stop_and_target_unchanged_by_optionality():
    #   the same series with explicit far barriers behaves exactly like the no-barrier plan (neither is touched at 50/500...
    #   except d2 low 50 equals the far stop 50: use 40 to stay clear).
    a = run(OPT, plan([pa(100)], pb(40), pa(500), days=4))
    b = run(OPT, noplan([pa(100)], days=4))
    assert a == b or (a.exit == b.exit and a.trade_ret_pct == b.trade_ret_pct and a.label == b.label and a.metric_value == b.metric_value)
