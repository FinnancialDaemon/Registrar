"""/v1/stats arithmetic (registrar-hub.md section 7): sample size and interval always shown, any rate below the owner's minimum
suppressed, nothing invented when a number is unset. Pure functions."""
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from registrar import hub_settings as HS
from registrar import hub_stats as S

pytestmark = pytest.mark.unit

CFG = {"min_sample_size": "5", "confidence_level": "0.90", "bootstrap_seed": "3", "bootstrap_resamples": "300"}


def grades(n, origin="system", vis="public", horizon="5_sessions", ex="1.5"):
    return [S.GradeRow(origin, vis, horizon, Decimal(ex) + i, date(2026, 3, 2) + timedelta(days=i * 7)) for i in range(n)]


def test_unset_minimum_refuses_and_names_it():
    with pytest.raises(HS.SettingMissing, match="min_sample_size"):
        S.compute(grades(9), [], {k: v for k, v in CFG.items() if k != "min_sample_size"})


def test_a_cell_below_the_minimum_is_suppressed_but_shows_its_size():
    c = S.compute(grades(4), [], CFG)["grades"][0]
    assert c["n"] == 4 and c["suppressed"] is True
    for k in ("mean_excess_pct", "median_excess_pct", "win_rate_vs_benchmark", "interval"):
        assert c[k] is None


def test_a_cell_at_the_minimum_carries_rates_sample_size_and_interval():
    c = S.compute(grades(5), [], CFG)["grades"][0]
    assert c["n"] == 5 and c["suppressed"] is False and c["clusters"] == 5
    assert c["mean_excess_pct"] == "3.500000" and c["median_excess_pct"] == "3.500000" and c["win_rate_vs_benchmark"] == "1.000000"
    assert c["interval"]["seed"] == 3 and c["interval"]["lower"] and c["interval"]["upper"]


def test_unset_interval_numbers_are_named_not_invented():
    c = S.compute(grades(6), [], {"min_sample_size": "5"})["grades"][0]
    assert c["interval"] is None and set(c["interval_unset"]) == {"confidence_level", "bootstrap_seed", "bootstrap_resamples"}
    assert c["mean_excess_pct"] is not None


def test_submitter_rows_count_without_ticker_or_id():
    rows = grades(3) + grades(3, origin="user", vis="submitter") + grades(3, origin="user", vis="public")
    cells = {c["source"]: c for c in S.compute(rows, [], CFG)["grades"]}
    assert cells["user"]["n"] == 6 and cells["user"]["submitter_rows"] == 3
    assert set(cells["user"]) == set(cells["system"])          # same shape; nothing but numbers
    assert not {"ticker", "symbol", "idea_id", "thesis_id"} & set(cells["user"])


def out(n, kind="tp_hit", ex="2", r="1.5", origin="system"):
    return [S.OutcomeRow(origin, Decimal(ex) if ex is not None else None, Decimal(r), kind, date(2026, 3, 2) + timedelta(days=i * 7)) for i in range(n)]


def test_outcome_cells_have_barrier_distribution_and_r_multiple_when_big_enough():
    c = S.compute([], out(4) + out(2, kind="sl_hit", ex="-1", r="-1"), CFG)["outcomes"][0]
    assert c["n"] == 6 and not c["suppressed"] and c["barriers"] == {"sl_hit": 2, "tp_hit": 4}
    assert c["mean_r_multiple"] == "0.666667"
    small = S.compute([], out(2), CFG)["outcomes"][0]
    assert small["suppressed"] and small["barriers"] is None and small["mean_r_multiple"] is None


def test_no_win_rate_without_the_benchmark():
    c = S.compute([], out(6, ex=None), CFG)["outcomes"][0]
    assert c["win_rate_vs_benchmark"] is None and c["no_benchmark"] == 6 and c["mean_excess_pct"] is None


def test_no_float_in_the_answer():
    def walk(x):
        assert not isinstance(x, float)
        for v in (x.values() if isinstance(x, dict) else x if isinstance(x, list) else ()):
            walk(v)
    walk(S.compute(grades(7), out(7), CFG))
    json.dumps(S.compute(grades(7), out(7), CFG))
