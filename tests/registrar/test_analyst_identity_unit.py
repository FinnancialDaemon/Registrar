"""R-99 version identity in the bundle check: the optional `analyst_identity` stamp of a frozen_thesis row (outside content_hash)."""
import copy

import pytest

from registrar import bundle as B
from registrar import track_record as T
from s4_helpers import INSTANCE, dumps, reseal_row, row, seal, sha

pytestmark = pytest.mark.unit

STAMP = {"status": "declared", "vendor": "VendorA", "model": "model-x", "prompt_version": "p1", "prompt_sha256": "a" * 64,
         "prompt_files": ["agents/analyst.md"], "source": "person_declaration"}


def frozen_row(stamp="absent"):
    r = reseal_row(row(1))
    if stamp != "absent":
        r["payload"]["analyst_identity"] = stamp
    return r


def check(r):
    return B.check_frozen(B.parse(dumps(seal([r], INSTANCE))).rows[0])


def test_old_bundle_without_the_stamp_still_verifies_and_is_unknown():
    f = check(frozen_row())
    assert f["analyst_identity"] is None


def test_stamp_is_parsed_and_the_content_hash_is_unchanged():
    r = frozen_row(copy.deepcopy(STAMP))
    f = check(r)
    assert f["analyst_identity"]["model"] == "model-x" and f["content_hash"] == sha(r["payload"]["content"])


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(status="bogus"),
    lambda s: s.update(extra=1),
    lambda s: s.pop("model"),
    lambda s: s.update(prompt_sha256="xyz"),
    lambda s: s.update(model="m" * 81),
    lambda s: s.update(vendor="a\x00b"),
    lambda s: s.update(prompt_files="agents"),
    lambda s: s.update(source="x" * 41),
    lambda s: s.update(status="undeclared"),        # undeclared must carry no vendor/model/prompt_version
])
def test_malformed_stamp_is_refused(mutate):
    s = copy.deepcopy(STAMP)
    mutate(s)
    with pytest.raises(B.BundleRefused):
        check(frozen_row(s))


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(vendor=None),                                  # declared needs vendor and model
    lambda s: s.update(model=None),
    lambda s: s.update(status="partial", vendor=None, model=None, prompt_version=None),   # partial needs at least one
    lambda s: s.update(source="somebody_else"),                       # pinned
    lambda s: s.update(prompt_sha256=None),                           # sha and files go together
    lambda s: s.update(prompt_files=[]),
    lambda s: s.update(model="m\u200bx"),                              # Cf: zero width space
    lambda s: s.update(vendor="a\u202eb"),                             # Cf: bidi override
    lambda s: s.update(prompt_version="a\u2028b"),                     # line separator
    lambda s: s.update(model="a\nb"),                                  # control
])
def test_status_field_rules_pinned_source_consistency_and_unicode_are_enforced(mutate):
    s = copy.deepcopy(STAMP)
    mutate(s)
    with pytest.raises(B.BundleRefused):
        check(frozen_row(s))


def test_text_fields_are_nfc_normalised():
    f = check(frozen_row({**STAMP, "model": "cafe\u0301"}))
    assert f["analyst_identity"]["model"] == "caf\u00e9"


def test_partial_with_one_field_is_accepted():
    s = {**STAMP, "status": "partial", "model": None, "prompt_version": None}
    assert check(frozen_row(s))["analyst_identity"]["status"] == "partial"


def test_undeclared_stamp_with_nulls_is_accepted():
    s = {**STAMP, "status": "undeclared", "vendor": None, "model": None, "prompt_version": None, "prompt_sha256": None, "prompt_files": []}
    assert check(frozen_row(s))["analyst_identity"]["status"] == "undeclared"


def test_stamp_key_is_not_allowed_on_other_kinds():
    r = row(3)
    r["payload"]["analyst_identity"] = copy.deepcopy(STAMP)
    with pytest.raises(B.BundleRefused):
        B.parse(dumps(seal([r], INSTANCE)))


def lv(label, ident, rv=1, origin="analyst"):
    return dict(rule_version=rv, origin=origin, label=label, metric="excess_return", metric_value="1.0", trade_ret_pct="1.0", basis="approved",
                adjustment="as_traded", bars_asof="2026-12-08", late_filed=False, data_quality_json=False, analyst_identity=ident)


def test_cohorts_group_by_analyst_version_only_when_asked_and_never_merge_versions():
    a = {"status": "declared", "vendor": "A", "model": "m1", "prompt_version": "p1", "prompt_sha256": "1" * 64}
    b = {**a, "model": "m2"}
    rows = [lv("hit", a), lv("miss", a), lv("hit", b), lv("hit", None)]
    plain = T.live_cohorts(rows, min_sample=1)
    assert len(plain) == 1 and "analyst_identity" not in plain[0]
    by = T.live_cohorts(rows, min_sample=1, by_analyst=True)
    assert len(by) == 3
    ids = {c["analyst_identity"]["model"] or c["analyst_identity"]["status"]: c["n_lineages"] for c in by}
    assert ids == {"m1": 2, "m2": 1, "unknown": 1}


def test_by_analyst_version_is_refused_for_historic_approx():
    with pytest.raises(T.TrackRecordError, match="by_analyst_version"):
        T.track_record("postgresql://unused", replay_mode="historic_approx", by_analyst_version=True)
