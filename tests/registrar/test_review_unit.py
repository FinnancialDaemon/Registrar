"""Review fixes (2026-11-18), pure: outside text cannot ride in unknown keys, malformed plans and non-finite numbers are refused
at ingest (not stored forever and failing at every track run), analysis_request cannot hide behind spelling."""
import copy

import pytest

from registrar.bundle import BundleRefused, check_frozen, parse
from s4_helpers import dumps, reseal_row, row, seal

pytestmark = pytest.mark.unit


def frozen(mutate):
    r = row(1)
    mutate(r["payload"]["content"])
    reseal_row(r)
    return parse(dumps(seal([r]))).rows[0]


def refused(mutate, match):
    with pytest.raises(BundleRefused, match=match):
        check_frozen(frozen(mutate))


def test_baseline_row_is_accepted():
    assert check_frozen(frozen(lambda c: None))["subject"] == "NVDA"


def test_unknown_evidence_key_is_refused():
    refused(lambda c: c["evidence"][0].update(snippet="outside text in a key nobody strips"), "evidence\\[0\\].*unknown")


def test_unknown_content_key_is_refused():
    refused(lambda c: c.update(scraped_page="outside text"), "unknown key")


@pytest.mark.parametrize("cond", [
    {"type": "close_above"},                                   # no level
    {"type": "close_above", "level": 0},
    {"type": "close_above", "level": -5},
    {"type": "close_above", "level": True},
    {"type": "close_above", "level": "190"},
    {"type": "close_above", "level": 190, "pct": 3},
    {"type": "pct_move_up", "pct": 3},                          # no from
    {"type": "pct_move_up", "pct": 0, "from": "last_close"},
    {"type": "pct_move_up", "pct": 3, "from": "yesterday"},
    {"type": "pct_move_up", "pct": 3, "from": "entry"},        # an entry condition cannot be relative to the entry
])
def test_malformed_entry_condition_is_refused(cond):
    refused(lambda c: c["plan"].update(entry=[cond]), "condition")


def test_malformed_stop_or_target_is_refused():
    refused(lambda c: c["plan"].update(stop={"type": "price_below"}), "condition")
    refused(lambda c: c["plan"].update(target={"type": "price_above", "level": float("inf")}), "non-finite")
    refused(lambda c: c["plan"].update(target={"type": "price_below", "level": 150}), "plan.stop / plan.target")   # a long's target is above


def test_pct_move_from_entry_is_allowed_in_a_stop():
    ok = frozen(lambda c: c["plan"].update(stop={"type": "pct_move_down", "pct": 5, "from": "entry"}))
    assert check_frozen(ok)["plan"]["stop"]["pct"] == 5


@pytest.mark.parametrize("kind", ["Analysis_Request", " analysis_request", "analysis_request\n", "ANALYSIS_REQUEST"])
def test_analysis_request_cannot_hide_behind_spelling(kind):
    refused(lambda c: c.update(trigger={"kind": kind, "ref": "x"}), "analysis_request")


def test_lens_fields_must_be_plain_values():
    refused(lambda c: c.update(lens={"name": {"x": 1}, "version": "1"}), "lens")
    refused(lambda c: c.update(lens={"name": "L", "version": ["1"]}), "lens")


@pytest.mark.parametrize("const", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_constants_are_refused(const):
    raw = ('{"envelope": {}, "pending": [' + const + ']}').encode()
    with pytest.raises(BundleRefused, match="non-finite|NaN|Infinity"):
        parse(raw)
