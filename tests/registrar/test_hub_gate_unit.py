"""The Hub gate (D35, registrar-hub.md section 7): week-clustered, seeded bootstrap over closed filled shadow outcomes of published theses.
Pure functions: no database. Every number is the owner's; unset = `closed: unset` naming it."""
import json
from datetime import date
from decimal import Decimal

import pytest

from registrar import hub_gate as G
from registrar import hub_settings as HS

pytestmark = pytest.mark.unit

FULL = {"gate_min_closed_filled": "6", "gate_min_span_days": "20", "gate_min_mean_excess_pct": "1.0", "confidence_level": "0.90",
        "bootstrap_seed": "7", "bootstrap_resamples": "2000"}


def obs(rows):
    """rows: (entry_date, exit_date, excess)"""
    return [G.Obs(f"t{i}", date.fromisoformat(e), date.fromisoformat(x), Decimal(v)) for i, (e, x, v) in enumerate(rows)]


# three weeks, 3 theses each; within a week every thesis has (almost) the same excess: one regime per week
WEEKS = [("2026-03-02", "2026-03-06", "5.0"), ("2026-03-03", "2026-03-06", "5.1"), ("2026-03-04", "2026-03-09", "4.9"),
         ("2026-03-09", "2026-03-13", "-3.0"), ("2026-03-10", "2026-03-13", "-3.1"), ("2026-03-11", "2026-03-16", "-2.9"),
         ("2026-03-16", "2026-03-20", "6.0"), ("2026-03-17", "2026-03-20", "6.1"), ("2026-03-18", "2026-03-27", "5.9")]


def test_every_unset_criterion_is_named_and_the_gate_is_closed_unset():
    r = G.evaluate(obs(WEEKS), {})
    assert r["state"] == "closed: unset"
    assert set(r["missing"]) == set(HS.GATE_KEYS)
    for k in HS.GATE_KEYS:
        r = G.evaluate(obs(WEEKS), {a: b for a, b in FULL.items() if a != k})
        assert r["state"] == "closed: unset" and r["missing"] == [k]


def test_unset_still_reports_the_sample_and_clusters_but_no_interval():
    r = G.evaluate(obs(WEEKS), {})
    assert r["n"] == 9 and r["clusters"] == 3 and r["interval"] is None


def test_clusters_are_iso_weeks_of_the_entry_date():
    assert G.week_key(date(2026, 3, 2)) == G.week_key(date(2026, 3, 8)) != G.week_key(date(2026, 3, 9))
    assert G.week_key(date(2026, 12, 31)) == G.week_key(date(2027, 1, 1))     # ISO week 53 of 2026 runs into January


def test_clustered_interval_is_wider_than_the_unclustered_one():
    a = G.evaluate(obs(WEEKS), FULL)
    cl, un = a["interval"], a["unclustered_interval"]
    width = lambda i: Decimal(i["upper"]) - Decimal(i["lower"])
    assert width(cl) > width(un)


def test_reproducible_with_the_recorded_seed_and_different_with_another():
    a, b = G.evaluate(obs(WEEKS), FULL), G.evaluate(obs(WEEKS), FULL)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert a["interval"]["seed"] == 7 and a["interval"]["resamples"] == 2000 and a["interval"]["confidence_level"] == "0.90"
    from datetime import timedelta
    many = obs([((date(2026, 3, 2) + timedelta(days=7 * i)).isoformat(), (date(2026, 3, 5) + timedelta(days=7 * i)).isoformat(), str(Decimal(i * 37 % 11) - 3))
                for i in range(15)])
    few = {**FULL, "bootstrap_resamples": "100"}
    x, y = G.evaluate(many, few), G.evaluate(many, {**few, "bootstrap_seed": "8"})
    assert (x["interval"]["lower"], x["interval"]["upper"]) != (y["interval"]["lower"], y["interval"]["upper"])


def test_report_holds_no_float_and_decimal_strings():
    r = G.evaluate(obs(WEEKS), FULL)

    def walk(x):
        if isinstance(x, float):
            raise AssertionError(x)
        if isinstance(x, dict):
            [walk(v) for v in x.values()]
        if isinstance(x, list):
            [walk(v) for v in x]
    walk(r)
    assert r["mean_excess_pct"] == "2.666667" and isinstance(r["interval"]["lower"], str)


def test_each_criterion_has_its_own_state_and_all_must_pass():
    r = G.evaluate(obs(WEEKS), {**FULL, "gate_min_mean_excess_pct": "-100", "gate_min_closed_filled": "6", "gate_min_span_days": "20"})
    crit = r["criteria"]
    assert crit["min_closed_filled"]["pass"] and crit["min_span_days"]["actual"] == 25 and crit["min_span_days"]["pass"]
    assert crit["min_mean_excess_pct"]["pass"]
    # the three weeks swing between +5 and -3: the lower bound of a 90% interval is below zero, so the gate stays closed
    assert Decimal(r["interval"]["lower"]) < 0 and crit["lower_bound_above_zero"]["pass"] is False
    assert r["state"] == "closed: criteria"


def test_gate_opens_only_when_every_criterion_passes():
    from datetime import timedelta
    starts = [date(2026, 3, 2) + timedelta(days=7 * i) for i in range(6)]
    good = obs([(d.isoformat(), (d + timedelta(days=3)).isoformat(), v) for d, v in zip(starts, ("2.0", "2.5", "3.0", "2.2", "2.8", "2.4"))])
    cfg = {**FULL, "gate_min_closed_filled": "6", "gate_min_span_days": "20", "gate_min_mean_excess_pct": "1.0"}
    r = G.evaluate(good, cfg)
    assert r["state"] == "open", r
    for k, v in (("gate_min_closed_filled", "7"), ("gate_min_span_days", "60"), ("gate_min_mean_excess_pct", "2.5")):
        assert G.evaluate(good, {**cfg, k: v})["state"] == "closed: criteria"


def test_no_observations_is_closed_not_an_error():
    r = G.evaluate([], FULL)
    assert r["state"] == "closed: criteria" and r["n"] == 0 and r["interval"] is None and r["mean_excess_pct"] is None


def test_gate_settings_validate_and_have_no_default():
    assert HS.validate("confidence_level", "0.95") == "0.95"
    for bad in ("1", "0.4", "abc", "1e-1"):
        with pytest.raises(ValueError):
            HS.validate("confidence_level", bad)
    assert HS.validate("gate_min_mean_excess_pct", "-0.5") == "-0.5"
    with pytest.raises(ValueError):
        HS.validate("bootstrap_resamples", "10")
    with pytest.raises(ValueError):
        HS.validate("min_sample_size", "0")
