"""Golden cases for labelling.hub_shadow (rule hub-shadow-1). Every expected number is computed by hand in the comments.
Plan values are test inputs: example, not a recommendation."""
import inspect
from datetime import date
from decimal import Decimal

import pytest

from labelling import LabellingError, Split, bar
from labelling import hub_shadow as H

D = Decimal
SESS = [date.fromisoformat(x) for x in ("2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06", "2026-03-09", "2026-03-10", "2026-03-11")]


def mk(rows, start=0):
    return [bar(SESS[start + i], *r) for i, r in enumerate(rows)]


def plan(valid="2026-03-06", stop_date="2026-03-11"):
    return H.hub_plan(plan_date="2026-02-27", entry_price="100", stop_price="95", target_price="110",
                      entry_valid_until=valid, time_stop_date=stop_date)


BENCH = mk([("200", "201", "199", "200"), ("200", "205", "199", "204")])


def run(rows, p=None, first=0, bench=BENCH, **kw):
    bars = mk(rows)
    n = len(bars)
    return H.simulate_hub(bars=bars, plan=p or plan(), sessions=SESS[:max(n, kw.pop("nsess", n))], first_session=SESS[first],
                          benchmark_bars=bench, **kw)


def test_fill_below_entry_then_target():
    # d1 o98 l97: low <= 100, fill min(98,100)=98; stop 95 not touched. d2 high 112 >= 110: exit 110.
    # ret = 12/98 = 12.244898; r = 12/(98-95) = 4; mfe: max point 110 -> 12.244898; mae: min point 98 -> 0.
    # benchmark open d1 200 -> close d2 204 = 2; excess 10.244898.
    o = run([("98", "99", "97", "98.5"), ("99", "112", "98", "111")])
    d = o.to_dict()
    assert (d["status"], d["barrier"], d["fill_price"], d["exit_price"]) == ("closed", "tp_hit", "98.000000", "110.000000")
    assert d["realized_return_pct"] == "12.244898" and d["r_multiple"] == "4.000000"
    assert d["mfe_pct"] == "12.244898" and d["mae_pct"] == "0.000000"
    assert d["benchmark_return_pct"] == "2.000000" and d["excess_pct"] == "10.244898"
    assert [e["kind"] for e in d["events"]] == ["entry_triggered", "tp_hit"] and d["complete"] is True
    assert d["window"]["dividends"] == "ignored"


def test_fill_at_entry_when_open_above_and_double_touch_is_a_stop():
    # d1 o101 l99: fill min(101,100)=100. d2 touches both (l94 <= 95, h111 >= 110): stop first, exit 95: ret -5, r -1, mae -5.
    o = run([("101", "102", "99", "100"), ("100", "111", "94", "100")])
    d = o.to_dict()
    assert (d["fill_price"], d["barrier"], d["exit_price"]) == ("100.000000", "sl_hit", "95.000000")
    assert (d["realized_return_pct"], d["r_multiple"], d["mfe_pct"], d["mae_pct"]) == ("-5.000000", "-1.000000", "0.000000", "-5.000000")


def test_gap_through_stop_exits_at_open():
    # d2 opens 93 <= 95: exit at the open 93: ret -7, r -7/5 = -1.4, mae -7.
    d = run([("101", "102", "99", "100"), ("93", "96", "92", "94")]).to_dict()
    assert (d["barrier"], d["exit_price"], d["realized_return_pct"], d["r_multiple"], d["mae_pct"]) == \
        ("sl_hit", "93.000000", "-7.000000", "-1.400000", "-7.000000")


def test_gap_above_target_exits_at_target():
    d = run([("101", "102", "99", "100"), ("112", "115", "111", "114")]).to_dict()
    assert (d["barrier"], d["exit_price"], d["realized_return_pct"], d["r_multiple"]) == ("tp_hit", "110.000000", "10.000000", "2.000000")


def test_fill_session_stop_exits_at_stop_price():
    # O3: d1 o99 l94: fill 99, low <= 95 -> exit at 95: ret -4/99 = -4.040404, r = -4/(99-95) = -1.
    d = run([("99", "101", "94", "96")]).to_dict()
    assert (d["fill_price"], d["exit_price"], d["barrier"], d["realized_return_pct"], d["r_multiple"]) == \
        ("99.000000", "95.000000", "sl_hit", "-4.040404", "-1.000000")


def test_fill_session_target_is_ignored_and_open_gap_below_stop():
    # fill session touching the target does not exit (order inside the bar unknown)
    d = run([("99", "115", "98", "112")]).to_dict()
    assert d["status"] == "open" and d["exit_price"] is None
    # fill at 93 (gap below the stop 95): the stop is hit at once, exit at the fill price 93, ret 0, r undefined
    d = run([("93", "99", "92", "98")]).to_dict()
    assert (d["fill_price"], d["exit_price"], d["realized_return_pct"], d["r_multiple"]) == ("93.000000", "93.000000", "0.000000", None)


TS = [("101", "102", "99", "100"), ("100", "105", "98", "101"), ("101", "106", "99", "102"), ("102", "107", "100", "104.5")]


def test_time_stop_at_close_and_open_position():
    # time stop 2026-03-05 (d4): exit at close 104.5: ret 4.5; mfe: high 107 -> 7; mae: low 98 -> -2.
    p = plan(valid="2026-03-04", stop_date="2026-03-05")
    d = run(TS, p).to_dict()
    assert (d["barrier"], d["exit_date"], d["exit_price"], d["realized_return_pct"], d["mfe_pct"], d["mae_pct"]) == \
        ("time_stop", "2026-03-05", "104.500000", "4.500000", "7.000000", "-2.000000")
    # same bars cut after d3: still open, unrealized (102-100)/100 = 2
    d = run(TS[:3], p).to_dict()
    assert (d["status"], d["last_session"], d["unrealized_return_pct"], d["excess_pct"]) == ("open", "2026-03-04", "2.000000", None)
    assert "benchmark_incomplete" in d["notes"]


def test_time_stop_rolls_to_next_session_when_not_a_session():
    p = plan(valid="2026-03-04", stop_date="2026-03-05")
    sess = [s for s in SESS if s != date(2026, 3, 5)][:4]
    rows = [TS[0], TS[1], TS[2], TS[3]]
    bars = [bar(s, *r) for s, r in zip(sess, rows)]
    o = H.simulate_hub(bars=bars, plan=p, sessions=sess, first_session=sess[0])
    assert o.barrier == "time_stop" and o.exit_date == sess[3] and "time_stop_rolled" in o.notes


def test_expired_unfilled():
    rows = [("102", "103", "101", "102")] * 3     # low never reaches 100
    d = run(rows, plan(valid="2026-03-04")).to_dict()
    assert d["status"] == "expired_unfilled" and d["events"] == [{"kind": "expired_unfilled", "date": "2026-03-04", "price": None}]
    assert run(rows[:2], plan(valid="2026-03-04")).status == "pending"     # not yet known


def test_cannot_fill_before_first_session():
    # d1 would fill and hit the target, but the thesis was filed for d2 on: no fill on d1
    rows = [("98", "112", "97", "111"), ("102", "103", "101", "102"), ("102", "103", "101", "102")]
    o = run(rows, plan(valid="2026-03-04"), first=1)
    assert o.fill_date is None and o.status == "expired_unfilled"
    # filed after the validity ended: expired at the first session reached
    o = run(rows, plan(valid="2026-03-02"), first=1)
    assert o.status == "expired_unfilled" and o.fill_date is None


def test_split_rescales_plan_prices():
    # 2-for-1 from d2: stop 47.5, target 55 on d2. d2 high 56 >= 55: exit at 55 raw = 110 in plan terms: ret 10, r 2.
    # benchmark d1 open 200 -> d2 close 210 = 5; excess 5.
    bench = mk([("200", "201", "199", "200"), ("200", "212", "199", "210")])
    rows = [("101", "102", "99", "100"), ("50", "56", "49", "55")]
    d = run(rows, bench=bench, splits=[Split(date(2026, 3, 3), D(2))]).to_dict()
    assert (d["barrier"], d["exit_price"], d["realized_return_pct"], d["r_multiple"], d["excess_pct"]) == \
        ("tp_hit", "55.000000", "10.000000", "2.000000", "5.000000")
    # without the split, the raw 50 would be a gap through the stop 95
    assert run(rows, bench=bench).barrier == "sl_hit"


def test_missing_bar_keeps_thesis_open_and_incomplete():
    bars = [bar(SESS[0], "101", "102", "99", "100"), bar(SESS[2], "93", "96", "92", "94")]
    o = H.simulate_hub(bars=bars, plan=plan(), sessions=SESS[:3], first_session=SESS[0], benchmark_bars=BENCH)
    assert (o.status, o.complete, o.last_session) == ("open", False, SESS[0]) and "incomplete_bars:2026-03-03" in o.notes


def test_deterministic_and_decimal_only():
    a = run(TS, plan(valid="2026-03-04", stop_date="2026-03-05")).to_json()
    assert a == run(TS, plan(valid="2026-03-04", stop_date="2026-03-05")).to_json()
    assert "float" not in inspect.getsource(H)
    assert H.RULE_VERSION == "hub-shadow-1"


@pytest.mark.parametrize("kw", [dict(stop_price="100"), dict(target_price="100"), dict(entry_valid_until="2026-03-12"), dict(entry_valid_until="2026-02-01")])
def test_bad_plan_refused(kw):
    base = dict(plan_date="2026-02-27", entry_price="100", stop_price="95", target_price="110", entry_valid_until="2026-03-06", time_stop_date="2026-03-11")
    with pytest.raises(LabellingError):
        H.hub_plan(**{**base, **kw})


SYM = [("100", "101", "99", "100"), ("100", "111", "100", "110"), ("110", "112", "109", "111"), ("111", "115", "110", "114"), ("114", "121", "113", "120")]
BEN = [("200", "201", "199", "200"), ("200", "205", "200", "204"), ("204", "210", "203", "208"), ("208", "215", "207", "214"), ("214", "221", "213", "220")]


def test_idea_grades():
    # horizon 2: symbol open d1 100 -> close d2 110 = 10; benchmark 200 -> 204 = 2; excess 8.
    # horizon 5: 100 -> 120 = 20; 200 -> 220 = 10; excess 10. Horizon 10 not reached.
    g = H.grade_idea(bars=mk(SYM), benchmark_bars=mk(BEN), sessions=SESS[:5], first_session=SESS[0], plan_date=date(2026, 2, 27), horizons=(2, 5, 10))
    assert [(x.horizon, x.excess_pct) for x in g] == [(2, D(8)), (5, D(10))]
    assert g[0].to_dict()["end_date"] == "2026-03-03"
    # a missing symbol bar on d3 blocks horizon 5 but not 2
    bars = [b for b in mk(SYM) if b.date != SESS[2]]
    g = H.grade_idea(bars=bars, benchmark_bars=mk(BEN), sessions=SESS[:5], first_session=SESS[0], plan_date=date(2026, 2, 27), horizons=(2, 5))
    assert [x.horizon for x in g] == [2]
    # default horizons are 5, 10, 15
    g = H.grade_idea(bars=mk(SYM), benchmark_bars=mk(BEN), sessions=SESS[:5], first_session=SESS[0], plan_date=date(2026, 2, 27))
    assert [x.horizon for x in g] == [5]


def test_idea_grade_starts_after_first_session():
    g = H.grade_idea(bars=mk(SYM), benchmark_bars=mk(BEN), sessions=SESS[:5], first_session=SESS[1], plan_date=date(2026, 2, 27), horizons=(2,))
    # d2 open 100 -> d3 close 111 = 11; benchmark 200 -> 208 = 4; excess 7
    assert g[0].excess_pct == D(7)


def test_fill_session_stop_counts_the_stop_price_in_mae():
    # fill 99 (open), stop 95 exit on the fill session: the position was at 95, so MAE = (95-99)/99 = -4.040404, never 0.
    d = run([("99", "101", "94", "96")]).to_dict()
    assert d["mae_pct"] == "-4.040404" and d["mae_pct"] == d["realized_return_pct"]


def test_golden_json_is_byte_identical():
    # A frozen scenario: fill d1 at min(98,100)=98 (open gap below entry); d2 high 112 >= 110: tp_hit at 110.
    # ret 12.244898, r 4, benchmark 200 -> 204 = 2, excess 10.244898. Any change to rule hub-shadow-1 must change RULE_VERSION instead.
    o = run([("98", "99", "97", "98.5"), ("99", "112", "98", "111")])
    assert o.to_json() == (
        '{"barrier":"tp_hit","benchmark_return_pct":"2.000000","complete":true,"events":[{"date":"2026-03-02","kind":"entry_triggered","price":"98.000000"},'
        '{"date":"2026-03-03","kind":"tp_hit","price":"110.000000"}],"excess_pct":"10.244898","exit_date":"2026-03-03","exit_price":"110.000000",'
        '"fill_date":"2026-03-02","fill_price":"98.000000","last_session":"2026-03-03","mae_pct":"0.000000","mfe_pct":"12.244898","notes":[],'
        '"r_multiple":"4.000000","realized_return_pct":"12.244898","rule_version":"hub-shadow-1","status":"closed","unrealized_return_pct":null,'
        '"window":{"dividends":"ignored","prices":"raw OHLC, plan prices rescaled for splits"}}')

