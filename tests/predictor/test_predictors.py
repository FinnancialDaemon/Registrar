from datetime import date

import pytest

from predictor import pit
from predictor.registry import get
from predictor_fixtures import EX_PARAMS, NULL_PARAMS, feed

pytestmark = pytest.mark.unit


def bundle(closes, vol=5_000_000, sym="AAA"):
    bars = [{"ts": date(2020, 1, 1 + i), "open": c, "high": c, "low": c, "close": c, "volume": float(vol),
             "data_quality": "event_time_cut"} for i, c in enumerate(closes)]
    from decimal import Decimal
    for b in bars:
        for k in ("open", "high", "low", "close"):
            b[k] = Decimal(str(b[k]))
    return {"symbol": sym, "as_of": bars[-1]["ts"], "mode": "historic_approx", "data_quality": "event_time_cut", "bars": bars}


P = dict(EX_PARAMS, liquidity_lookback=3)


def test_rule_v0_signals_after_three_down_closes():
    out = get("rule_v0").predict(bundle([10, 11, 12, 11.5, 11, 10.5]), P)
    assert len(out) == 1
    t = out[0]
    assert t["direction"] == "long" and t["symbol"] == "AAA" and t["ref_price"] == "10.500000"
    assert t["plan"]["entry"] == [{"type": "price_below", "level": "10.605000"}]
    assert t["plan"]["target"] == {"type": "pct_move_up", "pct": "3.0", "from": "entry"}
    assert t["plan"]["stop"] == {"type": "pct_move_down", "pct": "3.0", "from": "entry"}
    assert t["plan"]["max_holding_days"] == 10 and t["plan"]["entry_window_sessions"] == 1
    assert t["success"] == {"metric": "return", "threshold_pct": "0.0", "window_sessions": 5}


def test_rule_v0_provenance():
    t = get("rule_v0").predict(bundle([10, 11, 12, 11.5, 11, 10.5]), P)[0]
    r = get("rule_v0")
    assert (t["predictor_id"], t["version"]) == ("rule_v0", r.version)
    assert t["params_hash"] == r.params_hash(P) and t["code_hash"] == r.code_hash
    assert len(t["code_hash"]) == 64 and r.params_hash(P) != r.params_hash(dict(P, target_pct=4.0))


def test_rule_v0_no_signal_cases():
    r = get("rule_v0")
    assert r.predict(bundle([10, 11, 12, 11.5, 11, 11.2]), P) == []        # last close up
    assert r.predict(bundle([10, 10, 11, 10.5, 10.4]), P) == []            # only 2 down closes
    assert r.predict(bundle([12, 11, 10]), P) == []                        # not enough history
    assert r.predict(bundle([10, 11, 12, 11.5, 11, 10.5], vol=1), P) == []  # illiquid


def test_rule_v0_requires_every_param():
    with pytest.raises(ValueError):
        get("rule_v0").predict(bundle([10, 11, 12, 11, 10, 9]), {k: v for k, v in P.items() if k != "stop_pct"})


def test_null_random_is_seeded_and_pure():
    n = get("null_random")
    b = bundle([10, 11, 12, 11.5, 11, 10.5])
    runs = [bool(n.predict(dict(b, as_of=date(2020, 1, d)), dict(NULL_PARAMS, p=0.5))) for d in range(1, 29)]
    again = [bool(n.predict(dict(b, as_of=date(2020, 1, d)), dict(NULL_PARAMS, p=0.5))) for d in range(1, 29)]
    assert runs == again and any(runs) and not all(runs)
    assert n.predict(b, dict(NULL_PARAMS, p=0)) == [] and len(n.predict(b, dict(NULL_PARAMS, p=1))) == 1
    other = [bool(n.predict(dict(b, as_of=date(2020, 1, d)), dict(NULL_PARAMS, p=0.5, seed=8))) for d in range(1, 29)]
    assert other != runs


def test_predict_does_not_mutate_input():
    b = bundle([10, 11, 12, 11.5, 11, 10.5])
    import copy
    snap = copy.deepcopy(b)
    get("rule_v0").predict(b, P)
    assert b == snap
