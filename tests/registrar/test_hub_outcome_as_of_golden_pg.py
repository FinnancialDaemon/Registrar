"""Golden: a closed Hub outcome's `as_of` is the session day it closed (the exit session) and is never rewritten; a later change is a NEW
row (D7). Later ingests, tracking runs and bar revisions leave the closed row untouched. No field or route change."""
from datetime import date, datetime, timezone

import pytest

from registrar import clock

import hub_helpers as H
from test_hub_pg import configure, filed, hub, q, run_ingest, track  # noqa: F401  (hub is a fixture)

pytestmark = pytest.mark.postgres

CLOSED = "SELECT thesis_id, as_of, rule_version, status, realized_return_pct::text, r_multiple::text, excess_pct::text, \"window\"::text " \
         "FROM registrar.outcome ORDER BY thesis_id, as_of"


def test_a_closed_outcome_keeps_its_as_of_across_later_ingests_tracking_and_bar_revisions(hub):  # noqa: F811
    d, desk = hub
    filed(d, desk)
    first_run = datetime(2026, 3, 5, 22, 0, tzinfo=timezone.utc)                 # the day after the target was hit
    track(d, H.FakePrices(H.market()), at=first_run)
    golden = q(d["OWNER"], CLOSED)
    assert len(golden) == 1 and golden[0][1] == date(2026, 3, 4) and golden[0][3] == "closed"      # as_of = the session it closed (tp_hit 03-04)
    assert q(d["OWNER"], "SELECT detail->>'date' FROM registrar.thesis_event WHERE kind='tp_hit'") == [("2026-03-04",)]   # not the run day 03-05

    # a later ingest (another idea, received days later) and later tracking runs, with the benchmark and the symbol revised afterwards
    H.write(desk, H.make(idea_id="idea-2", bars_as_of="2026-03-09T21:00:00Z"), name="run2-1")
    assert [r.result for r in run_ingest(d, desk, at=datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc))] == ["ingested"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(2,)]
    revised = {("XYZ", date(2026, 3, 4)): (datetime(2026, 3, 12, 12, 0, tzinfo=timezone.utc), ("100", "100.5", "90", "92")),
               ("SPY", date(2026, 3, 4)): (datetime(2026, 3, 12, 12, 0, tzinfo=timezone.utc), ("200", "300", "199", "300"))}
    for at in (datetime(2026, 3, 13, 22, 0, tzinfo=timezone.utc), H.NOW):
        track(d, H.FakePrices(H.market(), revisions=revised), at=at)
    rows = q(d["OWNER"], CLOSED)
    assert golden[0] in rows                                                     # the closed row is byte-for-byte what it was
    assert [r for r in rows if r[0] == golden[0][0]] == [golden[0]]              # and no second row for that thesis
    # the reader's view carries the same as_of
    with clock.frozen(H.NOW):
        pub = q(d["RO"], "SELECT thesis_id, as_of FROM registrar.public_outcome WHERE thesis_id=%s", golden[0][0])
    assert pub == [(golden[0][0], date(2026, 3, 4))]
