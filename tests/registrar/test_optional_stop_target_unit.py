"""Stop and target are required in a frozen plan unless success.metric is excess_return (then each is optional)."""
import pytest

from registrar.bundle import BundleRefused, check_frozen, parse
from s4_helpers import dumps, reseal_row, row, seal

pytestmark = pytest.mark.unit
LONG_EXCESS, LONG_RETURN = 1, 11


def frozen(i, mutate):
    r = row(i)
    mutate(r["payload"]["content"])
    reseal_row(r)
    return parse(dumps(seal([r]))).rows[0]


def drop(*keys, metric=None, direction=None):
    def m(c):
        for k in keys:
            c["plan"].pop(k)
        if metric:
            c["success"]["metric"] = metric
        if direction:
            c["direction"] = direction
    return m


def test_existing_fixtures_unchanged():
    for i in (LONG_EXCESS, LONG_RETURN):
        assert "stop" in check_frozen(frozen(i, lambda c: None))["content"]["plan"]


@pytest.mark.parametrize("keys", [("stop", "target"), ("stop",), ("target",)])
def test_excess_return_accepts_missing(keys):
    plan = check_frozen(frozen(LONG_EXCESS, drop(*keys)))["content"]["plan"]
    assert all(k not in plan for k in keys)


@pytest.mark.parametrize("keys,name", [(("stop",), "stop"), (("target",), "target"), (("stop", "target"), "stop")])
def test_return_metric_refuses_missing(keys, name):
    with pytest.raises(BundleRefused, match=f"plan.{name} is missing"):
        check_frozen(frozen(LONG_RETURN, drop(*keys)))


def test_switching_metric_to_return_refuses():
    with pytest.raises(BundleRefused, match="plan.stop is missing"):
        check_frozen(frozen(LONG_EXCESS, drop("stop", "target", metric="return")))


def test_entry_and_limits_still_required_for_excess_return():
    for k in ("entry", "entry_window_sessions", "max_holding_days"):
        with pytest.raises(BundleRefused, match=f"plan.{k} is missing"):
            check_frozen(frozen(LONG_EXCESS, drop("stop", "target", k)))


def test_present_invalid_stop_still_refused_for_excess_return():
    def bad(c):
        c["plan"].pop("target")
        c["plan"]["stop"] = {"type": "price_below", "level": -1}
    with pytest.raises(BundleRefused, match="plan.stop"):
        check_frozen(frozen(LONG_EXCESS, bad))


def test_present_wrong_side_target_refused_for_excess_return():
    def bad(c):
        c["plan"].pop("stop")
        c["plan"]["target"] = {"type": "pct_move_down", "pct": 5, "from": "entry"}
    with pytest.raises(BundleRefused, match="must be"):
        check_frozen(frozen(LONG_EXCESS, bad))


def test_short_direction_without_stop_target_and_with_one():
    check_frozen(frozen(LONG_EXCESS, drop("stop", "target", direction="short")))
    def short_stop(c):
        c["direction"] = "short"
        c["plan"].pop("target")
        c["plan"]["stop"] = {"type": "pct_move_up", "pct": 5, "from": "entry"}
    check_frozen(frozen(LONG_EXCESS, short_stop))
    def short_bad(c):
        short_stop(c)
        c["plan"]["stop"] = {"type": "pct_move_down", "pct": 5, "from": "entry"}
    with pytest.raises(BundleRefused, match="must be"):
        check_frozen(frozen(LONG_EXCESS, short_bad))
