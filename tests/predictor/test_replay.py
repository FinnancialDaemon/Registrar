import json
from datetime import date

import pytest

from labelling import Rule
from predictor import pit
from predictor.holdout import HoldoutSealed, Seal
from predictor.registry import get
from predictor.replay import Universe, load_universe, replay
from predictor.store import MemoryStore
from predictor_fixtures import EX_PARAMS, NULL_PARAMS, RULE, feed

pytestmark = pytest.mark.unit
UNI = Universe((("AAA", None, None), ("BBB", None, None), ("CCC", date(2019, 1, 1), date(2019, 3, 31))))
START, END = date(2019, 1, 2), date(2019, 12, 31)


def run(pred="rule_v0", params=EX_PARAMS, store=None, f=None, seal=None, **kw):
    f = f or feed(("AAA", "BBB", "CCC", "SPY"))
    return replay(get(pred), params, UNI, START, END, rule=RULE, source=pit.Source(f, seal=seal),
                  store=store if store is not None else MemoryStore(), **kw)


def test_rerun_is_byte_identical():
    a, b = run(), run()
    assert a.to_json() == b.to_json() and a.predictions
    assert json.loads(a.to_json())["mode"] == "historic_approx"


def test_every_prediction_graded_with_provenance_and_mode():
    r = run()
    p = r.predictions[0]
    assert p["replay_mode"] == "historic_approx" and p["data_quality"] == "event_time_cut"
    assert p["outcome"]["rule_version"] == "rv-ex-1" and p["outcome"]["status"] in ("closed", "open", "not_triggered", "pending", "no_data")
    assert {"predictor_id", "version", "params_hash", "code_hash"} <= set(p["thesis"])
    assert r.predictions == sorted(r.predictions, key=lambda x: (x["symbol"], x["event_time"]))


def test_universe_validity_dates_respected():
    r = run()
    ccc = [p["event_time"] for p in r.predictions if p["symbol"] == "CCC"]
    assert all("2019-01-01" <= d <= "2019-03-31" for d in ccc)


def test_signals_use_only_data_up_to_t_and_grading_stops_at_end():
    f = feed(("AAA", "BBB", "CCC"))
    r = run(f=f)
    for p in r.predictions:
        assert p["event_time"] <= END.isoformat()
        o = p["outcome"]
        assert o["bars_asof"] == END.isoformat()
        for k in ("entry", "exit"):
            if o[k]:
                assert o[k]["date"] <= END.isoformat()


def test_slippage_comes_from_rule_input():
    a = run(); b = run()
    from decimal import Decimal
    hi = Rule("rv-ex-2", Decimal(50), Decimal(0), Decimal(1000), (1,), "as_traded")
    c = replay(get("rule_v0"), EX_PARAMS, UNI, START, END, rule=hi, source=pit.Source(feed(("AAA", "BBB", "CCC"))), store=MemoryStore())
    closed = lambda r: [p["outcome"]["trade_ret_pct"] for p in r.predictions if p["outcome"]["status"] == "closed"]
    assert closed(a) != closed(c)


def test_no_overlapping_positions_per_symbol():
    r = run()
    assert "skipped_busy" in r.counts
    spans = {}
    for p in r.predictions:
        o = p["outcome"]
        if o["entry"]:
            end = o["exit"]["date"] if o["exit"] else END.isoformat()
            for s, e in spans.get(p["symbol"], []):
                assert not (o["entry"]["date"] < e and s < end)
            spans.setdefault(p["symbol"], []).append((o["entry"]["date"], end))


def test_null_random_same_dates_universe():
    r = run("null_random", NULL_PARAMS)
    assert r.predictions and {p["symbol"] for p in r.predictions} <= {"AAA", "BBB", "CCC"}


def test_step_reduces_decision_dates():
    assert len(run(step=5).predictions) < len(run().predictions)


def test_trial_logged_and_counted():
    s = MemoryStore()
    r = run(store=s)
    assert r.trial_count == 1 and s.trial_count() == 1
    run(store=s)
    assert s.trial_count() == 2
    assert s.trials()[0]["kind"] == "replay" and s.trials()[0]["predictor_id"] == "rule_v0"


def test_window_touching_sealed_holdout_refused_before_any_fetch():
    f = feed(("AAA",))
    with pytest.raises(HoldoutSealed):
        replay(get("rule_v0"), EX_PARAMS, Universe((("AAA", None, None),)), date(2024, 6, 1), date(2025, 3, 1), rule=RULE,
               source=pit.Source(f, seal=Seal(date(2025, 1, 1), date(2025, 12, 31), False)), store=MemoryStore(),
               seal=Seal(date(2025, 1, 1), date(2025, 12, 31), False))
    assert f.calls == []


def test_excess_return_needs_benchmark_input():
    p = dict(EX_PARAMS, success_metric="excess_return")
    with pytest.raises(ValueError):
        run(params=p)
    r = run(params=p, benchmark="SPY")
    assert r.predictions


def test_load_universe(tmp_path):
    f = tmp_path / "u.txt"
    f.write_text("# c\nAAPL\nMSFT 2018-01-01 2023-06-30\n\n")
    u = load_universe(f)
    assert u.entries == (("AAPL", None, None), ("MSFT", date(2018, 1, 1), date(2023, 6, 30)))
