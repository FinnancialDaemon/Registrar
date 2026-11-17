from datetime import date

import pytest

from predictor import pit
from predictor.holdout import Seal
from predictor.registry import get
from predictor.replay import Universe
from predictor.store import MemoryStore
from predictor.walkforward import make_windows, walkforward
from predictor_fixtures import EX_PARAMS, RULE, feed

pytestmark = pytest.mark.unit


def test_windows_user_example_values():
    w = make_windows(date(2018, 1, 1), date(2024, 12, 31), 24, 6, 6)
    assert len(w) == 10
    assert (w[0].train_start, w[0].train_end, w[0].test_start, w[0].test_end) == (
        date(2018, 1, 1), date(2019, 12, 31), date(2020, 1, 1), date(2020, 6, 30))
    assert w[-1].test_end == date(2024, 12, 31) and w[1].train_start == date(2018, 7, 1)
    assert all(a.test_end < b.test_end for a, b in zip(w, w[1:]))


def test_windows_nothing_fits():
    assert make_windows(date(2018, 1, 1), date(2018, 12, 31), 24, 6, 6) == []


GRID = [dict(EX_PARAMS, target_pct=t) for t in (2.0, 4.0)]
UNI = Universe((("AAA", None, None), ("BBB", None, None), ("CCC", None, None)))


def wf(store, min_sample=1, objective="mean_trade_ret", seal=None, f=None):
    f = f or feed(("AAA", "BBB", "CCC"))
    return walkforward(get("rule_v0"), GRID, UNI, date(2018, 1, 1), date(2020, 12, 31), rule=RULE,
                       source=pit.Source(f, seal=seal), store=store, objective=objective, min_sample=min_sample,
                       train_months=12, test_months=6, step_months=6)


def test_params_chosen_on_train_only_and_oos_concatenated():
    s = MemoryStore()
    r = wf(s)
    assert len(r.windows) == 4
    for w in r.windows:
        assert w["chosen_params_hash"] in {get("rule_v0").params_hash(g) for g in GRID}
        assert set(w["train_scores"]) == {get("rule_v0").params_hash(g) for g in GRID}
    assert all(w["test_start"] <= p["event_time"] <= w["test_end"] for w in r.windows
               for p in r.window_predictions(w))
    assert len(r.oos_predictions) == sum(len(r.window_predictions(w)) for w in r.windows)


def test_trials_counted_per_candidate_per_window():
    s = MemoryStore()
    r = wf(s)
    assert r.trial_count == s.trial_count() == 4 * 2 + 4          # train per candidate + test per window
    assert {t["kind"] for t in s.trials()} == {"walkforward_train", "walkforward_test"}


def test_splits_stored_and_rerun_identical():
    s = MemoryStore()
    a = wf(s)
    assert len(s.splits()) >= 8 and a.to_json() == wf(MemoryStore()).to_json()


def test_no_eligible_params_when_min_sample_unmet():
    r = wf(MemoryStore(), min_sample=10**6)
    assert all(w["chosen_params_hash"] is None for w in r.windows) and r.oos_predictions == []


def test_train_does_not_see_test_period():
    f = feed(("AAA", "BBB", "CCC"))
    r = wf(MemoryStore(), f=f)
    for w in r.windows:
        for p in r.train_predictions(w):
            assert p["event_time"] <= w["train_end"]
            assert (p["outcome"]["bars_asof"] or "") <= w["train_end"]
