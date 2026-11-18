"""Envelope and row-shape checks (pure, no database): every tamper refuses the WHOLE bundle."""
import copy

import pytest

from registrar.bundle import BundleRefused, parse
from s4_helpers import INSTANCE, dumps, full, row, rows, seal, sha

pytestmark = pytest.mark.unit


def refused(bundle, match=None):
    with pytest.raises(BundleRefused, match=match):
        parse(dumps(bundle) if isinstance(bundle, dict) else bundle)


def test_real_shape_fixture_is_accepted():
    b = parse(dumps(full()))
    assert b.instance_id == INSTANCE and len(b.rows) == 15 and [r.id for r in b.rows] == list(range(1, 16))
    assert b.bundle_sha256 == full()["envelope"]["bundle_sha256"]


def test_empty_bundle_is_valid():
    b = parse(dumps(seal([])))
    assert b.rows == []


@pytest.mark.parametrize("edit,match", [
    (lambda e: e.update(format="analysts-outbox/2"), "format"),
    (lambda e: e.update(format="other"), "format"),
    (lambda e: e.update(count=14), "count"),
    (lambda e: e.update(first_id=2), "first_id"),
    (lambda e: e.update(last_id=99), "last_id"),
    (lambda e: e.update(bundle_sha256="0" * 64), "bundle_sha256"),
    (lambda e: e.update(instance_id="an-XYZ"), "instance_id"),
    (lambda e: e.update(instance_id="an-" + "A" * 32), "instance_id"),
    (lambda e: e.update(surprise=1), "unknown"),
    (lambda e: e.pop("bundle_sha256"), "envelope"),
])
def test_envelope_tamper_refuses(edit, match):
    b = full()
    edit(b["envelope"])
    refused(b, match)


def test_missing_parts_and_unknown_top_level_key():
    b = full(); del b["pending"]; refused(b, "pending")
    b = full(); del b["envelope"]; refused(b, "envelope")
    b = full(); b["extra"] = 1; refused(b, "unknown")
    refused(b"not json", "json")
    refused(b"[1,2]", "object")


def test_tampered_row_changes_the_sha():
    b = full()
    b["pending"][2]["payload"]["verdict"] = "approve"
    refused(b, "bundle_sha256")


def test_empty_bundle_must_have_null_ids():
    b = seal([]); b["envelope"]["first_id"] = 1
    refused(b, "first_id")


@pytest.mark.parametrize("mutate,match", [
    (lambda r: r.update(kind="report"), "kind"),
    (lambda r: r.update(at="2026-11-10 15:00"), "at"),
    (lambda r: r.update(id="1"), "id"),
    (lambda r: r.update(extra=1), "unknown"),
    (lambda r: r["payload"].update(surprise=1), "payload"),
    (lambda r: r["payload"].update(thesis_id=99), "thesis_id"),
])
def test_row_shape_refuses_whole_bundle(mutate, match):
    rs = rows(1, 2)
    mutate(rs[0])
    refused(seal(rs), match)


def test_ids_must_be_strictly_increasing():
    rs = list(reversed(rows(1, 2)))
    refused(seal(rs), "order|increasing|first_id")


def test_row_hash_is_over_the_canonical_row():
    b = parse(dumps(full()))
    assert b.rows[0].row_hash == sha(row(1)) and len(b.rows[0].row_hash) == 64
