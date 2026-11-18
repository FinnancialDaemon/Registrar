"""The gate: criteria validation and the registrar-side arithmetic, without a database."""
import copy
import json
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from registrar import gate

pytestmark = pytest.mark.unit
EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "gate_example.json"
NOW = datetime(2027, 6, 1, tzinfo=timezone.utc)


def example():
    return json.loads(EXAMPLE.read_text())


def test_example_file_is_valid_and_labelled():
    c = gate.validate(example())
    assert "NOT A RECOMMENDATION" in c["note"]
    assert {x["type"] for x in c["criteria"]} >= {"min_live_forward_lineages", "attestation", "llm_beats_rule_v0_forward"}


def test_the_code_ships_no_thresholds():
    """No default exists anywhere: an empty criteria file, or one with a missing parameter, is refused."""
    for bad in ({}, {"scope": {"origins": ["analyst"]}}, {"scope": {"origins": ["analyst"]}, "criteria": []}):
        with pytest.raises(gate.GateError):
            gate.validate(bad)
    c = example()
    del c["criteria"][0]["n"]
    with pytest.raises(gate.GateError, match="n"):
        gate.validate(c)


@pytest.mark.parametrize("mutate,match", [
    (lambda c: c["criteria"].append(dict(c["criteria"][0])), "duplicate"),
    (lambda c: c["criteria"][0].update(type="magic"), "type"),
    (lambda c: c["criteria"][0].update(extra=1), "extra"),
    (lambda c: c["criteria"][2].update(z=0), "z"),
    (lambda c: c["criteria"][2].update(min_n=1), "min_n"),
    (lambda c: c["criteria"][0].update(n=0), "n"),
    (lambda c: c["scope"].update(origins=[]), "origins"),
    (lambda c: c["scope"].update(origins=["robot"]), "origins"),
    (lambda c: c.update(unknown=1), "unknown"),
    (lambda c: c["criteria"][6].update(statement="  "), "statement"),
    (lambda c: c["criteria"][0].update(id="Bad Id"), "id"),
])
def test_validation_refuses(mutate, match):
    c = example()
    mutate(c)
    with pytest.raises(gate.GateError, match=match):
        gate.validate(c)


def test_excess_lower_bound_hand_computed():
    lb = gate.excess_lb([Decimal(1), Decimal(2), Decimal(3)], Decimal(2))
    assert float(lb["mean"]) == 2.0 and abs(float(lb["lb"]) - (2 - 2 / math.sqrt(3))) < 1e-9 and lb["n"] == 3


def test_max_drawdown_hand_computed():
    assert gate.max_drawdown([Decimal(x) for x in (3, -2, -4, 5, -1)]) == Decimal(6)    # cum 3,1,-3,2,1: peak 3 to trough -3
    assert gate.max_drawdown([Decimal(-1), Decimal(-1)]) == Decimal(2)                  # the peak starts at 0
    assert gate.max_drawdown([Decimal(1), Decimal(2)]) == Decimal(0)


def row(i, label="hit", ret=1, ex=1, live=True, weeks_ago=30, origin="analyst", exit_offset=0):
    return {"lineage_id": i, "origin": origin, "label": label, "live_forward": live, "received_at": NOW - timedelta(weeks=weeks_ago),
            "trade_ret_pct": None if ret is None else Decimal(ret), "excess_after_costs_pct": None if ex is None else Decimal(ex),
            "exit_date": date(2027, 1, 1) + timedelta(days=i + exit_offset)}


def small_gate(**over):
    c = {"scope": {"origins": ["analyst"]}, "criteria": [
        {"id": "n", "type": "min_live_forward_lineages", "n": 3},
        {"id": "w", "type": "min_forward_weeks", "weeks": 26},
        {"id": "ex", "type": "excess_lb_gt_benchmark", "gt": 0, "z": 1, "min_n": 3},
        {"id": "dd", "type": "max_drawdown_lt", "pct": 5},
        {"id": "base", "type": "excess_lb_gt_base_rate", "gt": 0, "z": 1, "min_n": 3},
        {"id": "llm", "type": "llm_beats_rule_v0_forward"},
        {"id": "att", "type": "attestation", "statement": "role separation"}]}
    c.update(over)
    return gate.validate(c)


def by_id(results):
    return {r.id: r for r in results}


def test_nothing_live_forward_is_insufficient_data_never_pass():
    res = by_id(gate.evaluate(small_gate(), [], NOW, {}))
    for k in ("n", "w", "ex", "dd", "base", "llm"):
        assert res[k].status == gate.INSUFFICIENT, k
    assert res["att"].status == gate.NOT_ATTESTED
    only_retro = by_id(gate.evaluate(small_gate(), [row(1, live=False), row(2, live=False)], NOW, {}))
    assert only_retro["n"].status == gate.INSUFFICIENT and "not live_forward" in only_retro["n"].detail


def test_counting_pass_fail_and_origin_scope():
    rows = [row(1), row(2), row(3, label="miss"), row(4, label="not_triggered", ret=None, ex=None), row(5, origin="user")]
    res = by_id(gate.evaluate(small_gate(), rows, NOW, {}))
    assert res["n"].status == gate.PASS and "3" in res["n"].detail          # 3 graded analyst lineages; user and not_triggered not counted
    res = by_id(gate.evaluate(small_gate(criteria=small_gate()["criteria"][:0] + [{"id": "n", "type": "min_live_forward_lineages", "n": 4}]), rows, NOW, {}))
    assert res["n"].status == gate.FAIL


def test_forward_weeks_from_first_live_forward_lineage():
    rows = [row(1, weeks_ago=30), row(2, weeks_ago=2), row(3, live=False, weeks_ago=100)]
    assert by_id(gate.evaluate(small_gate(), rows, NOW, {}))["w"].status == gate.PASS
    rows = [row(1, weeks_ago=25), row(2, weeks_ago=2)]
    assert by_id(gate.evaluate(small_gate(), rows, NOW, {}))["w"].status == gate.FAIL


def test_excess_uses_lower_bound_after_costs_and_needs_min_n():
    good = [row(i, ex=x) for i, x in enumerate((2, 3, 4), 1)]               # mean 3, sd 1, z=1: lb 3 - 1/sqrt3 > 0
    assert by_id(gate.evaluate(small_gate(), good, NOW, {}))["ex"].status == gate.PASS
    noisy = [row(i, ex=x) for i, x in enumerate((-10, 1, 12), 1)]           # mean 1, sd 11: lb < 0
    r = by_id(gate.evaluate(small_gate(), noisy, NOW, {}))["ex"]
    assert r.status == gate.FAIL and "lower bound" in r.detail
    few = by_id(gate.evaluate(small_gate(), good[:2], NOW, {}))["ex"]
    assert few.status == gate.INSUFFICIENT and "min_n" in few.detail


def test_drawdown_pass_fail_in_exit_order():
    rows = [row(1, ret=3, exit_offset=0), row(2, ret=-2, exit_offset=0), row(3, ret=-4, exit_offset=0)]
    assert by_id(gate.evaluate(small_gate(), rows, NOW, {}))["dd"].status == gate.FAIL        # dd 6 >= 5
    rows = [row(1, ret=3), row(2, ret=-2), row(3, ret=1)]
    assert by_id(gate.evaluate(small_gate(), rows, NOW, {}))["dd"].status == gate.PASS


def test_base_rate_and_rule_v0_have_no_registrar_data_and_are_never_passed():
    rows = [row(i) for i in range(1, 8)]
    res = by_id(gate.evaluate(small_gate(), rows, NOW, {}))
    assert res["base"].status == gate.INSUFFICIENT and "historic_approx" in res["base"].detail
    assert res["llm"].status == gate.INSUFFICIENT


def test_attestation_is_never_auto_passed():
    rows = [row(i) for i in range(1, 8)]
    assert by_id(gate.evaluate(small_gate(), rows, NOW, {}))["att"].status == gate.NOT_ATTESTED
    att = {"att": (True, "checked on the hosts", NOW)}
    r = by_id(gate.evaluate(small_gate(), rows, NOW, att))["att"]
    assert r.status == gate.ATTESTED and "checked on the hosts" in r.detail
    r = by_id(gate.evaluate(small_gate(), rows, NOW, {"att": (False, "retracted", NOW)}))["att"]
    assert r.status == gate.NOT_ATTESTED


def test_hash_is_over_canonical_json():
    c = example()
    assert gate.content_hash(c) == gate.content_hash(json.loads(json.dumps(c, indent=3)))
    d = copy.deepcopy(c)
    d["criteria"][0]["n"] = 99
    assert gate.content_hash(c) != gate.content_hash(d)
