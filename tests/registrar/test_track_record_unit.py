"""track_record pure core: counting, suppression, wilson, labelled modes, holdout invisibility. No database."""
import ast
import re
from decimal import Decimal
from pathlib import Path

import pytest

from registrar import track_record as T

pytestmark = pytest.mark.unit
MODULE = Path(T.__file__)


def live(label, rv=1, origin="analyst", metric="excess_return", mv="1.0", ret="1.0", basis="approved"):
    return dict(rule_version=rv, origin=origin, label=label, metric=metric, metric_value=mv, trade_ret_pct=ret, basis=basis,
                adjustment="as_traded", bars_asof="2026-12-08", late_filed=False, data_quality_json=False)


def hist(sym, day, label, ret, pid="rule_v0", src="replay", run=1, exit_day=None):
    d = exit_day or day
    return dict(predictor_id=pid, version="1", params_hash="a" * 64, symbol=sym, event_time=day, source=src, run_id=run,
                data_quality="event_time_cut",
                outcome={"status": "closed", "label": label, "trade_ret_pct": ret, "rule_version": "rv", "bars_asof": d,
                         "entry": {"date": day}, "exit": {"date": d}})


def test_wilson_known_value():
    lo, hi = T.wilson(8, 10)
    assert round(float(lo), 3) == 0.490 and round(float(hi), 3) == 0.943


def test_live_below_min_sample_shows_counts_only_no_rates():
    c = T.live_cohorts([live("hit"), live("miss")], min_sample=5)[0]
    assert c["suppressed"] and c["n_lineages"] == 2 and c["n_graded"] == 2
    assert not {"hit_rate", "hit_ci", "expectancy_pct", "excess_vs_benchmark"} & set(c)
    assert c["notice"] == "labelled input, not an instruction" and c["replay_mode"] == "live_forward"


def test_live_rates_with_interval_excess_and_quality():
    rows = [live("hit", mv="2.0", ret="3.0")] * 3 + [live("miss", mv="-1.0", ret="-2.0")] + [live("not_triggered", mv=None, ret=None)]
    c = T.live_cohorts(rows, min_sample=3)[0]
    assert (c["n_lineages"], c["hit"], c["miss"], c["n_graded"]) == (5, 3, 1, 4)
    assert c["hit_rate"] == "0.750000" and len(c["hit_ci"]) == 2 and Decimal(c["hit_ci"][0]) < Decimal("0.75") < Decimal(c["hit_ci"][1])
    assert c["excess_vs_benchmark"]["mean_pct"] == "1.250000" and c["excess_vs_benchmark"]["n"] == 4
    assert c["excess_vs_base_rate"].startswith("n/a")
    assert c["quality"]["basis"] == {"approved": 5} and c["labels"]["not_triggered"] == 1


def test_excess_only_from_excess_return_metric():
    rows = [live("hit", metric="return")] * 3
    c = T.live_cohorts(rows, min_sample=3)[0]
    assert c["excess_vs_benchmark"]["n"] == 0 and "suppressed" in c["excess_vs_benchmark"]


def test_cohorts_split_by_rule_version_and_origin_never_merged():
    rows = [live("hit", rv=1)] * 2 + [live("hit", rv=2)] + [live("miss", origin="user")]
    cs = T.live_cohorts(rows, min_sample=1)
    assert [(c["rule_version"], c["origin"], c["n_lineages"]) for c in cs] == [(1, "analyst", 2), (1, "user", 1), (2, "analyst", 1)]


def test_historic_labelled_dedup_and_holdout_invisible():
    preds = [hist("A", "2019-01-02", "hit", "2.0"), hist("A", "2019-01-02", "hit", "2.0", run=2),   # rerun replaces
             hist("B", "2019-02-01", "miss", "-1.0"),
             hist("C", "2024-06-03", "hit", "50.0"),                                      # event inside the holdout
             hist("D", "2019-12-30", "hit", "40.0", exit_day="2024-01-03")]             # exits inside the holdout
    cs = T.historic_cohorts(preds, min_sample=2, holdout_start="2024-01-01")
    assert len(cs) == 1
    c = cs[0]
    assert c["replay_mode"] == "historic_approx" and "never merged with live_forward" in c["label"]
    assert c["n_lineages"] == 2 and (c["hit"], c["miss"]) == (1, 1) and c["quality"]["sealed_holdout"] == "withheld"
    blob = repr(c)
    assert "2024" not in blob and "holdout_start" not in blob
    assert c["expectancy_pct"] == "0.500000"


def test_historic_without_holdout_row_is_not_dropped_but_all_rows_visible():
    cs = T.historic_cohorts([hist("A", "2024-06-03", "hit", "1.0")], min_sample=1, holdout_start=None)
    assert cs[0]["n_lineages"] == 1


def test_historic_excess_vs_base_rate_same_dates_and_suppression():
    mine = [hist("A", "2019-01-02", "hit", "3.0"), hist("B", "2019-01-03", "hit", "1.0")]
    nulls = [hist("A", "2019-01-02", "miss", "1.0", pid="null_random"), hist("B", "2019-01-03", "miss", "0.0", pid="null_random"),
             hist("Z", "2019-05-01", "hit", "9.0", pid="null_random")]
    cs = T.historic_cohorts(mine, min_sample=2, base_rate_rows=nulls)
    ex = cs[0]["excess_vs_base_rate"]
    assert (ex["base_n"], ex["base_mean_pct"], ex["excess_pct"]) == (2, "0.500000", "1.500000")
    cs = T.historic_cohorts(mine, min_sample=3, base_rate_rows=nulls)
    assert cs[0]["suppressed"] and "excess_vs_base_rate" not in cs[0]


def test_historic_cohorts_separate_per_predictor_version_source():
    preds = [hist("A", "2019-01-02", "hit", "1.0"), hist("A", "2019-01-02", "hit", "1.0", src="walkforward_oos")]
    assert len(T.historic_cohorts(preds, min_sample=1)) == 2


def test_module_issues_only_select_and_has_no_write_vocabulary():
    src = MODULE.read_text()
    sql_literals = [n.value for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for s in sql_literals:
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE|GRANT|COPY|CALL)\b", s, re.I) or " " not in s.strip() \
            or not re.match(r"\s*(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE|GRANT|COPY|CALL)\b", s, re.I), s
    statements = [s for s in sql_literals if re.match(r"\s*(SELECT|WITH|INSERT|UPDATE|DELETE)\b", s, re.I)]
    assert statements and all(re.match(r"\s*SELECT\b", s, re.I) for s in statements)
    code = re.sub(r'"""[\s\S]*?"""', "", src)
    for banned in (".executemany", ".copy(", "commit()", "predictor_app", "REGISTRAR_DSN", "config.dsn"):
        assert banned not in code, banned


def test_registrar_does_not_import_predictor():
    assert "predictor" not in {a.name.split(".")[0] for n in ast.walk(ast.parse(MODULE.read_text()))
                               if isinstance(n, (ast.Import, ast.ImportFrom)) for a in getattr(n, "names", [])
                               if isinstance(n, ast.Import)} and "from predictor" not in MODULE.read_text()


def test_provenance_absence_is_explicit_even_when_a_row_carries_nothing():
    c = T.live_cohorts([live("hit"), live("miss")], min_sample=1)[0]
    f = c["provenance"]["fields"]
    assert all(v["present"] == 0 and v["absent"] == 2 for v in f.values()) and f["lens_name"]["carried_by_format"] is True
    assert f["analyst_model"]["carried_by_format"] is False and "never guessed" in c["provenance"]["note"]
    d = T.live_cohorts([{**live("hit"), "provenance_present": {"lens_name": "g"}}, live("miss")], min_sample=1)[0]["provenance"]["fields"]["lens_name"]
    assert (d["present"], d["absent"]) == (1, 1)
