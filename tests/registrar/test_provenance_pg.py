"""Provenance is enforced at ingest, by a stored rule (no default), and refuses the whole bundle."""
import uuid

import pytest
from psycopg import errors

from conftest import connect
from registrar import clock
from registrar.bundle import BundleRefused
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, dumps, full, reseal_row, row, seal

pytestmark = pytest.mark.postgres


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


def go(pg, home, rows, inst=None):
    inst = inst or "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        return ingest(pg["APP"], dumps(seal(rows, inst)), home=home), inst


def with_lens(r):
    r["payload"]["content"]["lens"] = {"name": "growth", "version": "3"}
    return reseal_row(r)


def written(pg, inst):
    return q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0]


def test_no_rules_row_refuses_a_frozen_thesis_there_is_no_default(pg, temp_home):
    # rules rows can never be deleted, so "no provenance rule" is a latest rules row that lacks the key
    from registrar import rules
    rules.add(pg["APP"], {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1], "adjustment": "as_traded"}, "no provenance key")
    inst = "an-" + uuid.uuid4().hex
    with pytest.raises(BundleRefused, match="provenance"):
        go(pg, temp_home, [row(1)], inst)
    assert written(pg, inst) == 0


def test_explicit_empty_rule_applies_and_is_recorded(pg, temp_home):
    rv = add_rules(pg["APP"])
    r, inst = go(pg, temp_home, [row(1)])
    assert r.applied == [1]
    got = q(pg, "SELECT p.rule_version, p.required_json, p.present_json FROM registrar.version_provenance p JOIN registrar.thesis_versions v ON v.id=p.version_id "
                "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)
    assert got == [(rv, [], {})]


def test_missing_lens_refuses_the_whole_bundle(pg, temp_home):
    add_rules(pg["APP"], {"analyst": ["lens_name", "lens_version"], "user": [], "earnings_filter": []})
    inst = "an-" + uuid.uuid4().hex
    with pytest.raises(BundleRefused, match="lens_name") as e:
        go(pg, temp_home, full()["pending"], inst)         # the first thesis lacks a lens: nothing at all is written, not even the user thesis
    assert e.value.row_id == 1
    assert written(pg, inst) == 0
    assert q(pg, "SELECT count(*) FROM registrar.lineages WHERE instance_id=%s", inst)[0][0] == 0


def test_lens_present_is_stored_as_provenance(pg, temp_home):
    rv = add_rules(pg["APP"], {"analyst": ["lens_name", "lens_version"], "user": [], "earnings_filter": []})
    r, inst = go(pg, temp_home, [with_lens(row(1))])
    assert r.applied == [1]
    got = q(pg, "SELECT p.rule_version, p.required_json, p.present_json FROM registrar.version_provenance p JOIN registrar.thesis_versions v ON v.id=p.version_id "
                "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)
    assert got == [(rv, ["lens_name", "lens_version"], {"lens_name": "growth", "lens_version": "3"})]


def test_fields_the_format_does_not_carry_refuse_with_the_gap_named(pg, temp_home):
    """analyst model/vendor, prompt version and predictor code hash are not in analysts-outbox/1: requiring them refuses every
    analyst thesis, and the message says the format cannot carry them (nothing is invented)."""
    add_rules(pg["APP"], {"analyst": ["analyst_model", "prompt_version"], "user": [], "earnings_filter": []})
    inst = "an-" + uuid.uuid4().hex
    with pytest.raises(BundleRefused, match="not carried by analysts-outbox/1"):
        go(pg, temp_home, [with_lens(row(1))], inst)
    assert written(pg, inst) == 0


def test_rule_is_per_origin(pg, temp_home):
    add_rules(pg["APP"], {"analyst": ["lens_name"], "user": [], "earnings_filter": []})
    r, inst = go(pg, temp_home, [row(11)])                    # a user-origin thesis, no lens, user rule empty
    assert r.applied == [11]
    add_rules(pg["APP"], {"analyst": [], "user": ["lens_name"], "earnings_filter": []})
    with pytest.raises(BundleRefused, match="lens_name"):
        go(pg, temp_home, [row(11)])


def test_latest_rules_row_governs(pg, temp_home):
    add_rules(pg["APP"], {"analyst": ["lens_name"], "user": [], "earnings_filter": []})
    with pytest.raises(BundleRefused):
        go(pg, temp_home, [row(1)])
    add_rules(pg["APP"])                                       # a new row, explicit off
    r, _ = go(pg, temp_home, [row(1)])
    assert r.applied == [1]


def test_verdict_only_bundle_needs_no_provenance_rule_but_still_needs_model_and_vendor(pg, temp_home):
    add_rules(pg["APP"], {"analyst": ["lens_name"], "user": [], "earnings_filter": []})
    r, inst = go(pg, temp_home, [row(3)])                      # held: its version is not filed; no thesis, no provenance check
    assert r.held and not r.applied
    bad = row(3)
    bad["payload"]["model"] = ""
    with pytest.raises(BundleRefused, match="model"):
        go(pg, temp_home, [bad])


def test_provenance_rows_are_append_only(pg, temp_home):
    add_rules(pg["APP"])
    go(pg, temp_home, [row(1)])
    with connect(pg["APP"]) as c:
        for sql in ("UPDATE registrar.version_provenance SET rule_version = 1", "DELETE FROM registrar.version_provenance", "TRUNCATE registrar.version_provenance"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)
    with connect(pg["OWNER"]) as c:
        for sql in ("UPDATE registrar.version_provenance SET rule_version = 1", "DELETE FROM registrar.version_provenance"):
            with pytest.raises(errors.RaiseException):
                c.execute(sql)
