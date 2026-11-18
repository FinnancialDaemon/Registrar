"""Regression tests for defects found in review (malformed inputs must be refused, never wrap or divide by zero)."""
from datetime import date
from decimal import Decimal

import pytest

from labelling import LabellingError, Rule, Split, Success, bar, simulate
from labelling.model import D

pytestmark = pytest.mark.unit
BARS = [bar("2026-03-02", 100, 101, 99, 100), bar("2026-03-03", 100, 102, 99, 101), bar("2026-03-04", 101, 103, 100, 102)]
PLAN = {"entry": [{"type": "price_below", "level": "101"}], "stop": {"type": "pct_move_down", "pct": "5", "from": "entry"},
        "target": {"type": "pct_move_up", "pct": "5", "from": "entry"}, "entry_window_sessions": 2, "max_holding_days": 5}


def go(rule=None, success=None, splits=()):
    rule = rule or Rule("rv", Decimal(0), Decimal(0), Decimal(1000), (1,), "as_traded")
    return simulate(bars=BARS, plan=PLAN, rule=rule, direction="long", first_session=date(2026, 3, 2), ref_price=100,
                    success=success or Success("return", Decimal(1), 1), splits=splits)


def test_baseline_runs():
    assert go().status in ("closed", "open")


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", float("nan"), float("inf")])
def test_non_finite_numbers_refused(bad):
    with pytest.raises(LabellingError):
        D(bad)
    with pytest.raises(LabellingError):
        bar("2026-03-02", bad, 101, 99, 100)


def test_rule_notional_zero_refused():
    with pytest.raises(LabellingError):
        go(Rule("rv", Decimal(0), Decimal(0), Decimal(0), (1,), "as_traded"))


def test_rule_negative_costs_refused():
    with pytest.raises(LabellingError):
        go(Rule("rv", Decimal(-5), Decimal(0), Decimal(1000), (1,), "as_traded"))
    with pytest.raises(LabellingError):
        go(Rule("rv", Decimal(0), Decimal(-1), Decimal(1000), (1,), "as_traded"))


def test_negative_window_sessions_refused_not_wrapped():
    with pytest.raises(LabellingError):
        go(success=Success("return", Decimal(1), -1))


def test_negative_track_session_refused_not_wrapped():
    with pytest.raises(LabellingError):
        go(Rule("rv", Decimal(0), Decimal(0), Decimal(1000), (-1,), "as_traded"))


@pytest.mark.parametrize("ratio", ["0", "-2"])
def test_nonpositive_split_ratio_refused(ratio):
    with pytest.raises(LabellingError):
        go(splits=(Split(date(2026, 3, 3), Decimal(ratio)),))
