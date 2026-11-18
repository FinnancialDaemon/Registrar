"""predictor report: pure arithmetic on hand-built predictions (no DB, no network). All numbers are test inputs:
example, not a recommendation."""
import math
from datetime import date
from pathlib import Path

import pytest

from predictor import report as R

pytestmark = pytest.mark.unit
GOLDEN = Path(__file__).parent / "golden_report.txt"
Z = 1.959964


def P(pid, sym, day, ret, label, *, status="closed", entry=None, exit_=None, version="0.1", ph="aaaa", source="replay",
      run_id=1, conf=None, ch="c1"):
    o = {"status": status, "label": label, "trade_ret_pct": ret, "rule_version": "rv-ex-1", "bars_asof": exit_ or day,
         "entry": {"date": entry or day, "session": 0} if status in ("closed", "open") else None,
         "exit": {"date": exit_ or day, "session": 2} if status == "closed" else None}
    th = {"symbol": sym}
    if conf is not None:
        th["confidence"] = conf
    return {"predictor_id": pid, "version": version, "params_hash": ph, "code_hash": ch, "symbol": sym, "event_time": day,
            "replay_mode": "historic_approx", "source": source, "run_id": run_id, "outcome": o, "thesis": th}


def bench(rows):  # (ts, open, close)
    return [{"ts": t, "open": o, "close": c} for t, o, c in rows]


BENCH = bench([("2019-03-01", "100", "101"), ("2019-03-04", "101", "102"), ("2019-03-05", "102", "103"),
               ("2019-03-06", "103", "104"), ("2019-03-07", "104", "104"), ("2019-03-08", "104", "105")])
# rule_v0: 4 graded (3 hit, 1 miss), 1 not_triggered, 1 no_data
RULE = [
    P("rule_v0", "AAA", "2019-03-01", "2.000000", "hit", entry="2019-03-04", exit_="2019-03-05"),   # bench (102->103)... see test
    P("rule_v0", "BBB", "2019-03-04", "4.000000", "hit", entry="2019-03-05", exit_="2019-03-06"),
    P("rule_v0", "CCC", "2019-03-05", "-3.000000", "miss", entry="2019-03-06", exit_="2019-03-08"),
    P("rule_v0", "DDD", "2019-03-06", "1.000000", "hit", entry="2019-03-07", exit_="2019-03-08"),
    P("rule_v0", "EEE", "2019-03-06", None, "not_triggered", status="not_triggered"),
    P("rule_v0", "FFF", "2019-03-07", None, "no_data", status="no_data"),
]
NULL = [
    P("null_random", "AAA", "2019-03-01", "1.000000", "hit", ph="nnnn", entry="2019-03-04", exit_="2019-03-05"),
    P("null_random", "GGG", "2019-03-04", "-1.000000", "miss", ph="nnnn", entry="2019-03-05", exit_="2019-03-06"),
    P("null_random", "HHH", "2019-03-05", "0.000000", "miss", ph="nnnn", entry="2019-03-06", exit_="2019-03-07"),
    P("null_random", "III", "2019-03-06", "-2.000000", "miss", ph="nnnn", entry="2019-03-07", exit_="2019-03-08"),
    P("null_random", "JJJ", "2019-03-20", "9.000000", "hit", ph="nnnn", entry="2019-03-21", exit_="2019-03-22"),  # other date
]
TRIALS = [{"predictor_id": "rule_v0", "version": "0.1", "params_hash": "aaaa", "universe_hash": "u1", "kind": "replay",
           "result": {"counts": {"no_data_symbols": ["ZZZ"]}}},
          {"predictor_id": "null_random", "version": "0.1", "params_hash": "nnnn", "universe_hash": "u1", "kind": "replay",
           "result": {"counts": {"no_data_symbols": []}}},
          {"predictor_id": "rule_v0", "version": "0.1", "params_hash": "bbbb", "universe_hash": "u1", "kind": "replay",
           "result": {}}]


def build(preds, **kw):
    args = dict(min_sample=4, benchmark="SPY", benchmark_bars=BENCH, trials=TRIALS, rule={"rule_version": "rv-ex-1",
                "slippage_bps": 5, "commission_per_order": 0, "notional": 1000}, base_rate_predictor="null_random")
    args.update(kw)
    return R.build_report(preds, **args)


def cohort(rep, pid):
    return next(c for c in rep["cohorts"] if c["predictor_id"] == pid)


def wilson(h, n, z=Z):
    p = h / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - m, c + m


def test_counts_and_hit_rate_with_wilson_interval():
    c = cohort(build(RULE + NULL), "rule_v0")
    assert (c["n_lineages"], c["hit"], c["miss"], c["n_graded"]) == (6, 3, 1, 4)
    assert c["status"] == {"closed": 4, "no_data": 1, "not_triggered": 1}
    assert not c["suppressed"] and float(c["hit_rate"]) == pytest.approx(0.75, abs=1e-6)
    lo, hi = wilson(3, 4)
    assert float(c["hit_ci"][0]) == pytest.approx(lo, abs=1e-5) and float(c["hit_ci"][1]) == pytest.approx(hi, abs=1e-5)


def test_expectancy_drawdown_holding():
    c = cohort(build(RULE + NULL), "rule_v0")
    assert c["expectancy_pct"] == "1.000000"          # (2+4-3+1)/4
    # exit order: 03-05 +2, 03-06 +4, 03-08 CCC -3, 03-08 DDD +1 -> cum 2,6,3,4 ; peak 6, trough 3
    assert c["max_drawdown_pct"] == "3.000000"
    assert c["holding_days_mean"] == "1.250000"       # 1,1,2,1


def test_excess_vs_benchmark_open_to_close():
    c = cohort(build(RULE + NULL), "rule_v0")
    # bench: open(entry day) -> close(exit day): AAA 101->103 =1.980198, BBB 102->104 =1.960784,
    # CCC 103->105 =1.941748, DDD 104->105 = 0.961538
    b = [(103 - 101) / 101 * 100, (104 - 102) / 102 * 100, (105 - 103) / 103 * 100, (105 - 104) / 104 * 100]
    ex = [2 - b[0], 4 - b[1], -3 - b[2], 1 - b[3]]
    assert float(c["excess_vs_benchmark"]["mean_pct"]) == pytest.approx(sum(ex) / 4, abs=1e-5)
    assert c["excess_vs_benchmark"]["n"] == 4


def test_excess_vs_null_base_rate_on_same_dates():
    c = cohort(build(RULE + NULL), "rule_v0")
    base = c["excess_vs_base_rate"][0]
    # same event dates as the rule's closed trades: 03-01,03-04,03-05,03-06 -> null closed there: 1,-1,0,-2 (JJJ excluded)
    assert base["base_n"] == 4 and base["base_mean_pct"] == "-0.500000"
    assert base["excess_pct"] == "1.500000"          # 1.0 - (-0.5)


def test_null_cohort_is_the_base_rate_itself():
    c = cohort(build(RULE + NULL), "null_random")
    assert c["excess_vs_base_rate"] == "n/a: this cohort is the base rate"


def test_trial_counts_printed_and_per_predictor():
    rep = build(RULE + NULL)
    assert rep["trials"]["total"] == 3
    assert cohort(rep, "rule_v0")["trials"] == 2 and cohort(rep, "null_random")["trials"] == 1
    assert "trials logged: 3 total" in R.render_text(rep)


def test_no_data_symbols_from_trials():
    assert cohort(build(RULE + NULL), "rule_v0")["no_data_symbols"] == ["ZZZ"]


def test_no_data_symbols_scoped_to_cohort_and_last_fold():
    def T(kind, end, syms):
        return {"predictor_id": "rule_v0", "version": "0.1", "params_hash": "aaaa", "universe_hash": "u1", "kind": kind,
                "window_end": end, "result": {"counts": {"no_data_symbols": syms}}}
    trials = [T("replay", "2024-12-31", ["SKHY"]), T("walkforward_test", "2019-12-31", ["ARM", "ZZZ"]),
              T("walkforward_test", "2024-12-31", ["SKHY", "ARM"])]
    rep = build(RULE + NULL, trials=trials)
    assert cohort(rep, "rule_v0")["no_data_symbols"] == ["SKHY"]
    wf = [dict(p, source="walkforward_oos") for p in RULE]
    rep = R.build_report(wf, min_sample=3, trials=trials)
    assert cohort(rep, "rule_v0")["no_data_symbols"] == ["ARM", "SKHY"]  # ZZZ (earlier fold) not listed
    wf2 = wf + [P("rule_v0", "ARM", "2019-03-08", "1.0", "hit", source="walkforward_oos")]
    assert "ARM" not in cohort(R.build_report(wf2, min_sample=3, trials=trials), "rule_v0")["no_data_symbols"]


def test_suppression_below_min_sample_prints_counts_only():
    rep = build(RULE + NULL, min_sample=5)
    c = cohort(rep, "rule_v0")
    assert c["suppressed"] and c["n_graded"] == 4 and c["status"]["closed"] == 4
    for k in ("hit_rate", "hit_ci", "expectancy_pct", "max_drawdown_pct", "holding_days_mean", "excess_vs_benchmark",
              "excess_vs_base_rate"):
        assert k not in c
    txt = R.render_text(rep)
    assert "suppressed" in txt and "0.75" not in txt.split("rule_v0")[1].split("null_random")[0]


def test_lineages_counted_once_across_reruns():
    again = [dict(p, run_id=2) for p in RULE]
    c = cohort(build(RULE + again + NULL), "rule_v0")
    assert c["n_lineages"] == 6 and c["hit"] == 3


def test_latest_run_wins_for_a_duplicate_lineage():
    changed = dict(RULE[0], run_id=2, outcome=dict(RULE[0]["outcome"], label="miss", trade_ret_pct="-1.000000"))
    c = cohort(build(RULE + [changed] + NULL), "rule_v0")
    assert (c["hit"], c["miss"]) == (2, 2)


def test_beats_null_comparison_with_a_null_predictor_input():
    """A cohort identical to the base rate shows zero excess over it."""
    twin = [dict(p, predictor_id="twin") for p in NULL]
    rep = build(NULL + twin, base_rate_predictor="null_random")
    assert cohort(rep, "twin")["excess_vs_base_rate"][0]["excess_pct"] == "0.000000"


def test_base_rate_pool_too_small_is_suppressed():
    rep = build(RULE + NULL[:1], min_sample=1)
    base = cohort(rep, "rule_v0")["excess_vs_base_rate"][0]
    rep2 = build(RULE + NULL[:1], min_sample=2)
    assert cohort(rep2, "rule_v0")["suppressed"] is False
    assert "excess_pct" in base
    assert "excess_pct" not in cohort(rep2, "rule_v0")["excess_vs_base_rate"][0] and \
        cohort(rep2, "rule_v0")["excess_vs_base_rate"][0]["base_n"] == 1


def test_no_base_rate_cohort_is_stated():
    assert cohort(build(RULE), "rule_v0")["excess_vs_base_rate"] == "n/a: no null_random cohort in the stored output"


def test_missing_benchmark_is_stated_not_guessed():
    c = cohort(build(RULE + NULL, benchmark=None, benchmark_bars=None), "rule_v0")
    assert c["excess_vs_benchmark"].startswith("n/a: no benchmark")


def test_min_sample_is_required_not_defaulted():
    with pytest.raises(ValueError, match="min_sample"):
        build(RULE, min_sample=None)


def test_walkforward_and_replay_are_separate_cohorts():
    wf = [dict(p, source="walkforward_oos", ph="wf1") for p in RULE]
    rep = build(RULE + wf + NULL)
    assert {(c["predictor_id"], c["source"]) for c in rep["cohorts"]} == {
        ("rule_v0", "replay"), ("rule_v0", "walkforward_oos"), ("null_random", "replay")}


def test_walkforward_oos_merges_params_hashes():
    a, b = P("rule_v0", "A", "2019-03-01", "1", "hit", source="walkforward_oos", ph="p1"), \
        P("rule_v0", "B", "2019-03-04", "1", "hit", source="walkforward_oos", ph="p2")
    c = cohort(build([a, b], min_sample=1), "rule_v0")
    assert c["n_lineages"] == 2


def test_sealed_holdout_rows_are_withheld_unless_opened():
    seal = {"start": date(2019, 3, 6), "end": date(2019, 12, 31)}
    rep = build(RULE + NULL, holdout=seal, opened=set())
    c = cohort(rep, "rule_v0")
    assert c["n_lineages"] == 1     # only AAA starts and ends before 03-06; BBB exits on 03-06, the rest are inside
    assert "withheld" in R.render_text(rep)
    rep2 = build(RULE + NULL, holdout=seal, opened={("rule_v0", "0.1", "c1", "aaaa")})
    assert cohort(rep2, "rule_v0")["n_lineages"] == 6
    assert cohort(rep2, "null_random")["n_lineages"] == 1      # null not opened: its own holdout rows stay hidden


def test_trade_exiting_inside_the_holdout_is_withheld():
    seal = {"start": date(2019, 3, 6), "end": date(2019, 12, 31)}
    p = P("rule_v0", "ZZ", "2019-03-04", "5", "hit", entry="2019-03-05", exit_="2019-03-06")
    assert R.build_report([p], min_sample=1, holdout=seal, opened=set())["cohorts"] == []


def test_calibration_skipped_with_reason_without_confidence_or_bins():
    c = cohort(build(RULE + NULL), "rule_v0")
    assert c["calibration"].startswith("skipped: no stated confidence")
    rep = build([dict(p, thesis={"symbol": p["symbol"], "confidence": 0.7}) for p in RULE], calibration_bins=None)
    assert cohort(rep, "rule_v0")["calibration"].startswith("skipped: no calibration_bins")


def test_calibration_bins_when_available():
    preds = [P("rule_v0", f"S{i}", "2019-03-0%d" % (i + 1), "1" if i < 3 else "-1", "hit" if i < 3 else "miss", conf=0.7)
             for i in range(4)]
    c = cohort(build(preds, calibration_bins=[0, 0.5, 1.0], min_sample=4), "rule_v0")
    b = c["calibration"][1]
    assert b["n"] == 4 and b["stated_mean"] == "0.700000" and b["observed"] == "0.750000"
    c2 = cohort(build(preds, calibration_bins=[0, 0.5, 1.0], min_sample=5), "rule_v0")
    assert c2["suppressed"]


def test_known_weaknesses_and_label_in_every_report():
    t = R.render_text(build(RULE + NULL))
    assert "historic_approx" in t and "survivorship" in t and "restated" in t and "price-only" in t
    assert "cost model" in t.lower() and "slippage_bps=5" in t


def test_deterministic_and_golden():
    a = R.render_text(build(RULE + NULL))
    b = R.render_text(build(list(reversed(RULE + NULL))))
    assert a == b
    assert a == GOLDEN.read_text()


def test_opening_is_per_code_hash_and_params_hash_not_per_version():
    seal = {"start": date(2019, 3, 6), "end": date(2019, 12, 31)}
    other_code = [{**p, "code_hash": "c2"} for p in RULE]
    other_params = [{**p, "params_hash": "bbbb"} for p in RULE]
    opened = {("rule_v0", "0.1", "c1", "aaaa")}
    assert cohort(build(RULE, holdout=seal, opened=opened), "rule_v0")["n_lineages"] == 6
    assert cohort(build(other_code, holdout=seal, opened=opened), "rule_v0")["n_lineages"] == 1   # same version, new code
    assert cohort(build(other_params, holdout=seal, opened=opened), "rule_v0")["n_lineages"] == 1  # same version, new params
