"""The third thesis origin, `earnings_filter` (a filter pick the user sent for review): graded separately from `user` and `analyst`.
No database. Rows of registrar.rules recorded before the origin existed (two provenance keys) stay readable."""
from pathlib import Path

import pytest

import registrar
from registrar import bundle as B
from registrar import cli, filing, gate, provenance, rules, track_record as T
from s4_helpers import relabel, row

pytestmark = pytest.mark.unit
THREE = ("analyst", "user", "earnings_filter")
BASE = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1], "adjustment": "as_traded", "min_sample": 1}
LEGACY = {**BASE, "provenance_required": {"analyst": [], "user": []}}
CURRENT = {**BASE, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}


def frozen(rs):
    return B.check_frozen(B._parse_row(rs))


def test_one_list_of_origins_everywhere_including_the_migration():
    assert B.ORIGINS == provenance.ORIGINS == gate.ORIGINS == THREE
    sql = (Path(registrar.__file__).parent / "migrations" / "0026_earnings_filter_origin.sql").read_text()
    assert "lineages_origin_check" in sql and all(f"'{o}'" in sql for o in THREE)


def test_bundle_accepts_the_origin_without_any_extra_field():
    r = relabel([row(11)], "earnings_filter")[0]
    del r["payload"]["content"]["edge_assessment"]          # same source requirements as the others: nothing extra here
    from s4_helpers import reseal_row
    assert frozen(reseal_row(r))["origin"] == "earnings_filter"


@pytest.mark.parametrize("bad", ["robot", "Earnings_filter", "earnings_filter ", ""])
def test_bundle_refuses_an_unknown_origin_and_names_the_allowed_ones(bad):
    with pytest.raises(B.BundleRefused, match="analyst, user, earnings_filter"):
        frozen(relabel([row(11)], bad)[0])


def test_bundle_refuses_payload_and_content_origin_that_differ():
    r = row(11)
    r["payload"]["origin"] = "earnings_filter"              # content still says user
    with pytest.raises(B.BundleRefused, match="differs from content.origin"):
        frozen(r)


def test_a_new_rules_row_must_state_all_three_origins():
    assert rules.validate(CURRENT) is CURRENT
    with pytest.raises(rules.RulesError, match="earnings_filter"):
        rules.validate(LEGACY)
    # add() refuses before it connects: the DSN is never used
    with pytest.raises(rules.RulesError, match="earnings_filter"):
        rules.add("postgresql://nobody@127.0.0.1:1/none", LEGACY)


def test_a_stored_two_key_row_stays_readable():
    assert rules.validate(LEGACY, stored=True) is LEGACY
    assert rules.to_rule(7, LEGACY) == rules.to_rule(7, CURRENT)
    assert rules.validate(CURRENT, stored=True) is CURRENT


@pytest.mark.parametrize("keys", [("analyst",), ("analyst", "earnings_filter"), ("user", "earnings_filter"), ()])
def test_stored_rows_accept_only_the_two_known_shapes(keys):
    with pytest.raises(rules.RulesError):
        rules.validate({**BASE, "provenance_required": {k: [] for k in keys}}, stored=True)


def test_legacy_rule_checks_analyst_and_user_as_before():
    policy = {"rule_version": 3, "provenance": {"analyst": ["lens_name"], "user": []}}
    assert filing._check_provenance({"origin": "user", "lens_name": None, "lens_version": None}, policy, 1) == {}
    with pytest.raises(B.BundleRefused, match="lens_name"):
        filing._check_provenance({"origin": "analyst", "lens_name": None, "lens_version": None}, policy, 1)


def test_legacy_rule_refuses_an_earnings_filter_thesis_and_says_what_to_run():
    policy = {"rule_version": 3, "provenance": {"analyst": [], "user": []}}
    with pytest.raises(B.BundleRefused) as e:
        filing._check_provenance({"origin": "earnings_filter", "lens_name": None, "lens_version": None}, policy, 42)
    msg = str(e.value)
    assert e.value.row_id == 42
    for part in ("rules version 3", "provenance_required.earnings_filter", "registrar rules show", "registrar rules add --from",
                 "ingest the same bundle again", "nothing"):
        assert part in msg, part


def test_current_rule_applies_to_earnings_filter():
    policy = {"rule_version": 4, "provenance": {"analyst": [], "user": [], "earnings_filter": ["lens_name"]}}
    with pytest.raises(B.BundleRefused, match="lens_name"):
        filing._check_provenance({"origin": "earnings_filter", "lens_name": None, "lens_version": None}, policy, 1)
    f = {"origin": "earnings_filter", "lens_name": "growth", "lens_version": "1"}
    assert filing._check_provenance(f, policy, 1) == {"lens_name": "growth", "lens_version": "1"}


def _row(i, origin, label="hit"):
    from datetime import date, datetime, timezone
    from decimal import Decimal
    return {"lineage_id": i, "origin": origin, "label": label, "live_forward": True, "filed_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
            "trade_ret_pct": Decimal(1), "excess_after_costs_pct": Decimal(1), "exit_date": date(2026, 12, 1)}


def _graded(scope):
    from datetime import datetime, timezone
    criteria = gate.validate({"scope": {"origins": scope}, "criteria": [{"id": "n", "type": "min_live_forward_lineages", "n": 3}]})
    rows = [_row(1, "analyst"), _row(2, "earnings_filter"), _row(3, "earnings_filter"), _row(4, "user")]
    return gate.evaluate(criteria, rows, datetime(2027, 1, 1, tzinfo=timezone.utc), {})[0]


def test_an_analyst_gate_does_not_count_filter_picks():
    r = _graded(["analyst"])
    assert r.status == gate.FAIL and r.detail.startswith("1 graded")


def test_a_gate_scope_may_name_the_new_origin_if_the_user_chooses():
    r = _graded(["analyst", "earnings_filter"])
    assert r.status == gate.PASS and r.detail.startswith("3 graded")


def test_the_shipped_example_gate_still_counts_analyst_only():
    import json
    ex = json.loads((Path(__file__).resolve().parents[2] / "examples" / "gate_example.json").read_text())
    assert ex["scope"] == {"origins": ["analyst"]}


def test_track_record_cohorts_never_merge_the_three_origins():
    rows = [dict(rule_version=1, origin=o, label="hit", metric="excess_return", metric_value="1.0", trade_ret_pct="1.0", basis="approved",
                 adjustment="as_traded", bars_asof=None, late_filed=False, data_quality_json=False) for o in THREE]
    assert [(c["origin"], c["n_lineages"]) for c in T.live_cohorts(rows, min_sample=1)] == [("analyst", 1), ("earnings_filter", 1), ("user", 1)]


def test_track_record_refuses_an_unknown_origin_before_connecting():
    with pytest.raises(T.TrackRecordError, match="analyst, user, earnings_filter"):
        T.track_record("postgresql://nobody@127.0.0.1:1/none", origin="robot")


@pytest.mark.parametrize("argv", [["thesis", "list"], ["track-record"]])
def test_cli_origin_filter_takes_the_three_values_only(argv):
    for o in THREE:
        assert cli._parser().parse_args(argv + ["--origin", o]).origin == o
    assert cli.main(argv + ["--origin", "robot"]) == 2
    assert "earnings_filter" in cli.__doc__
