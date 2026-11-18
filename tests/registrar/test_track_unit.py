"""Pure helpers of the shadow tracker: first eligible session, reference price, rules validation."""
from datetime import date, datetime, timezone

import pytest

from labelling import bar
from registrar import rules, track

pytestmark = pytest.mark.unit
U = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731


@pytest.mark.parametrize("frozen,expected", [
    (U(2026, 11, 10, 13, 0), date(2026, 11, 10)),     # 08:00 ET, before the open: that day's session is still ahead
    (U(2026, 11, 10, 14, 30), date(2026, 11, 10)),    # exactly the 09:30 ET open
    (U(2026, 11, 10, 14, 31), date(2026, 11, 11)),    # one minute into the session: never the same-day past
    (U(2026, 11, 10, 15, 0), date(2026, 11, 11)),
    (U(2026, 11, 10, 21, 30), date(2026, 11, 11)),    # after the close
    (U(2026, 7, 10, 13, 29), date(2026, 7, 10)),      # summer: 09:29 EDT
    (U(2026, 7, 10, 13, 31), date(2026, 7, 11)),
])
def test_first_session_is_the_first_open_after_frozen_at(frozen, expected):
    assert track.first_session(frozen) == expected


def test_ref_price_is_the_last_complete_close_at_or_before_as_of():
    bars = [bar("2026-11-09", 1, 2, 1, 1.5), bar("2026-11-10", 2, 3, 2, 2.5), bar("2026-11-11", 3, 4, 3, 3.5)]
    assert track.ref_price(bars, U(2026, 11, 10, 14, 0)).date == date(2026, 11, 9)    # Nov 10 is still trading (09:00 ET)
    assert track.ref_price(bars, U(2026, 11, 10, 21, 0)).date == date(2026, 11, 10)   # 16:00 ET: the close is in
    assert track.ref_price(bars, U(2026, 11, 8, 12, 0)) is None


GOOD = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5, 20, 60], "adjustment": "as_traded"}


def test_rules_to_labelling_rule():
    r = rules.to_rule(7, GOOD)
    assert r.rule_version == "r7" and r.track_sessions == (1, 5, 20, 60) and r.adjustment == "as_traded"
    assert str(r.slippage_bps) == "5" and str(r.notional) == "1000"


@pytest.mark.parametrize("bad", [
    {k: v for k, v in GOOD.items() if k != "notional"},
    {**GOOD, "notional": 0},
    {**GOOD, "slippage_bps": -1},
    {**GOOD, "track_sessions": []},
    {**GOOD, "track_sessions": [0, 5]},
    {**GOOD, "adjustment": ""},
    {**GOOD, "unknown_key": 1},
    {**GOOD, "max_ingest_lag_hours": -3},
])
def test_rules_validation_refuses(bad):
    with pytest.raises(rules.RulesError):
        rules.validate(bad)


def test_nothing_in_the_library_has_a_default_politics():
    """Mechanism vs politics: no rule value is supplied by the code."""
    with pytest.raises(rules.RulesError):
        rules.validate({})
