"""Optional content keys `recommendation` and `earnings` (Analysts).

Shapes accepted, shapes refused, and the proof that old bundles still
validate with unchanged hashes. Pure: no database."""
import pytest

from registrar.bundle import (BundleRefused, check_earnings,
                              check_frozen, check_recommendation, parse,
                              sha256)
from s4_helpers import dumps, full, reseal_row, row, seal

pytestmark = pytest.mark.unit

WAIT = {"action": "wait", "reason": "Earnings in 3 sessions",
        "wait_for": "the report on 2026-12-02"}
EARN = {"next_report_date": "2026-12-02", "inside_window": True,
        "source": "datafeeder"}


def frozen(mutate):
    r = row(1)
    mutate(r["payload"]["content"])
    reseal_row(r)
    return parse(dumps(seal([r]))).rows[0]


# ---------------------------------------------------------- recommendation
@pytest.mark.parametrize("rec", [
    {"action": "enter", "reason": "Breakout confirmed"},
    {"action": "avoid", "reason": "x" * 300},
    WAIT,
    {"action": "wait", "reason": "r", "wait_for": "y" * 300},
])
def test_recommendation_accepted(rec):
    assert check_recommendation(rec) == rec


@pytest.mark.parametrize("rec,match", [
    ("enter", "object"),
    (None, "object"),
    ({"action": "enter"}, "keys"),
    ({"reason": "r"}, "keys"),
    ({"action": "buy", "reason": "r"}, "action"),
    ({"action": "enter", "reason": "r", "wait_for": "x"}, "keys"),
    ({"action": "avoid", "reason": "r", "wait_for": "x"}, "keys"),
    ({"action": "wait", "reason": "r"}, "keys"),
    ({"action": "enter", "reason": "r", "extra": 1}, "keys"),
    ({"action": "enter", "reason": ""}, "reason"),
    ({"action": "enter", "reason": "   "}, "reason"),
    ({"action": "enter", "reason": 5}, "reason"),
    ({"action": "enter", "reason": "x" * 301}, "reason"),
    ({"action": "enter", "reason": "bad\x07"}, "reason"),
    ({"action": "wait", "reason": "r", "wait_for": ""}, "wait_for"),
    ({"action": "wait", "reason": "r", "wait_for": "y" * 301}, "wait_for"),
    ({"action": "wait", "reason": "r", "wait_for": None}, "wait_for"),
])
def test_recommendation_refused(rec, match):
    with pytest.raises(BundleRefused, match=match):
        check_recommendation(rec)


# ---------------------------------------------------------------- earnings
@pytest.mark.parametrize("e", [
    EARN,
    {"next_report_date": "2026-12-02", "inside_window": False,
     "source": "datafeeder"},
    {"next_report_date": "2026-12-02", "inside_window": None,
     "source": "unknown"},
    {"next_report_date": None, "inside_window": None, "source": "unknown"},
    {"next_report_date": None, "inside_window": None,
     "source": "datafeeder"},
])
def test_earnings_accepted(e):
    assert check_earnings(e) == e


def _e(**kw):
    out = dict(EARN)
    out.update(kw)
    return out


@pytest.mark.parametrize("e,match", [
    ([], "exactly the keys"),
    ({"next_report_date": None, "inside_window": None}, "exactly the keys"),
    (dict(EARN, extra=1), "exactly the keys"),
    (_e(next_report_date="2026-13-01"), "calendar date"),
    (_e(next_report_date="2026-02-30"), "calendar date"),
    (_e(next_report_date="2026-12-02T00:00:00Z"), "YYYY-MM-DD"),
    (_e(next_report_date="02/12/2026"), "YYYY-MM-DD"),
    (_e(next_report_date=20261202), "YYYY-MM-DD"),
    (_e(inside_window="yes"), "inside_window"),
    (_e(inside_window=1), "inside_window"),
    (_e(next_report_date=None, inside_window=True), "must be null"),
    (_e(next_report_date=None, inside_window=False), "must be null"),
    (_e(source="eventhub"), "source"),
    (_e(source=None), "source"),
])
def test_earnings_refused(e, match):
    with pytest.raises(BundleRefused, match=match):
        check_earnings(e)


# --------------------------------------------------- through check_frozen
def test_both_keys_accepted_in_a_frozen_thesis_and_hashed():
    def add(c):
        c["recommendation"] = dict(WAIT)
        c["earnings"] = dict(EARN)
    r = frozen(add)
    out = check_frozen(r)
    assert out["content"]["recommendation"] == WAIT
    assert out["content"]["earnings"] == EARN
    assert out["content_hash"] == sha256(r.payload["content"])


@pytest.mark.parametrize("key,value", [
    ("recommendation", {"action": "wait", "reason": "r"}),
    ("recommendation", {"action": "enter", "reason": "r", "wait_for": "x"}),
    ("earnings", _e(next_report_date=None, inside_window=True)),
    ("earnings", _e(source="other")),
])
def test_bad_shape_refuses_the_frozen_thesis(key, value):
    with pytest.raises(BundleRefused, match=key):
        check_frozen(frozen(lambda c: c.update({key: value})))


def test_altering_recommendation_after_hashing_is_refused():
    r = row(1)
    r["payload"]["content"]["recommendation"] = {"action": "enter",
                                                 "reason": "r"}
    reseal_row(r)
    r["payload"]["content"]["recommendation"]["action"] = "avoid"
    with pytest.raises(BundleRefused, match="content_hash"):
        check_frozen(parse(dumps(seal([r]))).rows[0])


def test_old_bundles_still_validate_with_unchanged_hashes():
    b = full()
    parsed = parse(dumps(b))
    assert parsed.bundle_sha256 == b["envelope"]["bundle_sha256"]
    n = 0
    for r in parsed.rows:
        if r.kind != "frozen_thesis":
            continue
        c = r.payload["content"]
        assert "recommendation" not in c and "earnings" not in c
        out = check_frozen(r)
        assert out["content_hash"] == r.payload["content_hash"] == sha256(c)
        assert "recommendation" not in out["content"]
        n += 1
    assert n >= 1


# ------------------------------------- the final contract (Analysts side)
def test_contract_cases_named_by_analysts():
    with pytest.raises(BundleRefused, match="keys"):       # missing reason
        check_recommendation({"action": "enter"})
    for k in EARN:                                         # missing key
        e = dict(EARN)
        del e[k]
        with pytest.raises(BundleRefused, match="exactly the keys"):
            check_earnings(e)
    with pytest.raises(BundleRefused, match="calendar date"):
        check_earnings(_e(next_report_date="2026-02-30"))
    with pytest.raises(BundleRefused, match="must be null"):
        check_earnings(_e(next_report_date=None, inside_window=True))


@pytest.mark.parametrize("key", ["size", "sizing", "quantity", "shares",
                                 "qty", "notional", "position_size"])
def test_order_keys_inside_the_objects_are_refused(key):
    # no separate order-key scan exists in the Registrar: the closed key
    # sets refuse any extra key, order-like names included
    with pytest.raises(BundleRefused, match="keys"):
        check_recommendation({"action": "enter", "reason": "r", key: 10})
    with pytest.raises(BundleRefused, match="keys"):
        check_recommendation(dict(WAIT, **{key: 10}))
    with pytest.raises(BundleRefused, match="exactly the keys"):
        check_earnings(dict(EARN, **{key: 10}))


def test_next_report_date_refuses_non_ascii_digits():
    """Full-width digits match \\d unless the pattern is ASCII-only."""
    import pytest
    from registrar import bundle
    e = {"next_report_date": "２０２６-12-01",
         "inside_window": False, "source": "datafeeder"}
    with pytest.raises(bundle.BundleRefused):
        bundle.check_earnings(e, "r1")
