"""Provenance rule (rules.provenance_required) and the check, without a database."""
import pytest

from registrar import provenance, rules

pytestmark = pytest.mark.unit
BASE = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1], "adjustment": "as_traded"}


def test_rule_shape_validated():
    rules.validate({**BASE, "provenance_required": {"analyst": ["lens_name"], "user": [], "earnings_filter": []}})
    rules.validate({**BASE, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}})   # explicit off is allowed, and recorded
    off = {"user": [], "earnings_filter": []}
    for bad in ({"analyst": []}, {**off, "analyst": [], "user": ["nope"]}, {**off, "analyst": "lens_name"}, [], {**off, "analyst": [], "x": []},
                {**off, "analyst": ["lens_name", "lens_name"]}):
        for stored in (False, True):
            with pytest.raises(rules.RulesError):
                rules.validate({**BASE, "provenance_required": bad}, stored=stored)


def test_no_default_rule_in_code():
    assert not hasattr(provenance, "DEFAULT") and not hasattr(provenance, "DEFAULTS")


def test_extract_reads_only_what_the_format_carries():
    f = {"lens_name": "growth", "lens_version": "2"}
    assert provenance.extract(f) == {"lens_name": "growth", "lens_version": "2"}
    assert provenance.extract({"lens_name": None, "lens_version": None}) == {}
    assert provenance.extract({"lens_name": "  ", "lens_version": "1"}) == {"lens_version": "1"}
    assert set(provenance.CARRIED) == {"lens_name", "lens_version"}
    assert set(provenance.FIELDS) - set(provenance.CARRIED) == {"analyst_model", "analyst_vendor", "prompt_version", "predictor_code_hash"}


def test_missing_lists_required_fields_absent():
    rule = {"analyst": ["lens_name", "prompt_version"], "user": [], "earnings_filter": []}
    assert provenance.missing("analyst", {"lens_name": "g"}, rule) == ["prompt_version"]
    assert provenance.missing("user", {}, rule) == []
    assert provenance.missing("analyst", {"lens_name": "g"}, {"analyst": ["lens_name"], "user": []}) == []


def test_explain_names_fields_the_format_cannot_carry():
    msg = provenance.explain(["lens_name", "prompt_version"])
    assert "prompt_version" in msg and "not carried" in msg and "lens_name" in msg
