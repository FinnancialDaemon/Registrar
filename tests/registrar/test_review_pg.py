"""Review fixes (2026-11-18) on real Postgres: manual identity values, a disabled guard trigger, the price-series cache of the
tracker, and the live_forward filter of track_record."""
import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from conftest import connect
from registrar import clock, doctor, rules, track
from registrar import track_record as T
from registrar.filing import ingest
from registrar.prices import Series
from s4_helpers import FakePrices, GOOD_RULES, add_rules, dumps, full, market, reseal_row, row, seal

pytestmark = pytest.mark.postgres
U = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731


@pytest.fixture(autouse=True)
def _provenance_rule(pg):
    add_rules(pg["APP"])


def test_client_cannot_choose_an_identity_value_beyond_the_sequence(pg):
    """OVERRIDING SYSTEM VALUE lets the app role pick ids; a huge rules.version would stay the 'latest rules row' forever."""
    with connect(pg["APP"]) as c:
        with pytest.raises(psycopg.errors.RaiseException, match="identity"):
            c.execute("INSERT INTO registrar.rules (version, params) OVERRIDING SYSTEM VALUE VALUES (900001, '{}')")
        with pytest.raises(psycopg.errors.RaiseException, match="identity"):
            c.execute("INSERT INTO registrar.job_runs (id, job, started_at, finished_at, status) OVERRIDING SYSTEM VALUE "
                      "VALUES (900001, 'x', now(), now(), 'ok')")
        # the normal path is untouched
        v = c.execute("INSERT INTO registrar.rules (params) VALUES ('{}') RETURNING version").fetchone()[0]
        assert v < 900001


def test_doctor_fails_when_a_guard_trigger_is_disabled(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    with connect(pg["OWNER"]) as o:
        o.execute("ALTER TABLE registrar.rules DISABLE TRIGGER no_update_delete")
        try:
            res = {r.name: r for r in doctor.run()}
            assert res["append-only"].status == "FAIL" and "rules" in res["append-only"].detail
        finally:
            o.execute("ALTER TABLE registrar.rules ENABLE TRIGGER no_update_delete")
    assert {r.name: r for r in doctor.run()}["append-only"].status == "OK"


class StartAwarePrices(FakePrices):
    """Like DataFeeder: only bars from `start` on are returned."""

    def series(self, symbol, start, asof):
        s = super().series(symbol, start, asof)
        return Series(bars=[b for b in s.bars if b.date >= start], splits=s.splits, delisted=s.delisted, bars_asof=s.bars_asof)


def test_series_cache_does_not_truncate_an_earlier_as_of(pg, temp_home):
    """Two theses on the same symbol; the one filed second has the EARLIER as_of. The first fetch must not cut off the bars
    the second needs for its reference price."""
    inst = "an-" + uuid.uuid4().hex
    late = row(1)
    late["id"], late["thesis_id"] = 1, 1
    c = late["payload"]["content"]
    c["as_of"] = "2026-11-25T14:00:00Z"
    for e in c["evidence"]:
        e["known_at"] = "2026-11-25T13:00:00Z"
    late["payload"]["thesis_id"], late["payload"]["frozen_at"], late["at"] = 1, "2026-11-25T15:00:00Z", "2026-11-25T15:00:00Z"
    reseal_row(late)
    early = row(1)
    early["id"], early["thesis_id"] = 2, 2
    early["payload"]["thesis_id"] = 2
    with clock.frozen(U(2026, 11, 25, 20, 0)):
        ingest(pg["APP"], dumps(seal([late, early], inst)), home=temp_home)
    rv = rules.add(pg["APP"], {**GOOD_RULES, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}, note="test example")
    res = track.run_track(pg["APP"], StartAwarePrices(market()), rule_version=rv, now=U(2026, 11, 25, 22, 0), instance_id=inst)
    assert res["errors"] == 0
    with connect(pg["RO"]) as q:
        refs = q.execute("SELECT v.as_of::date, p.session_date, p.price FROM registrar.plan_refs p JOIN registrar.thesis_versions v ON v.id=p.version_id "
                         "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s ORDER BY v.id", (inst,)).fetchall()
    by_asof = {str(a): (str(s), float(p)) for a, s, p in refs}
    assert by_asof["2026-11-10"] == ("2026-11-09", 188.0)       # the earlier thesis still gets its reference close
    assert by_asof["2026-11-25"][0] == "2026-11-24"       # as_of 09:00 ET Nov 25: the last complete close is Nov 24


def test_track_record_leaves_out_lineages_filed_after_the_decision_cutoff(pg, temp_home):
    """A thesis ingested after its simulated entry is hindsight: the gate already excludes it from live_forward, and so must
    track_record (it was counting it in the live_forward cohort)."""
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(U(2026, 11, 20, 12, 0)):          # the entry fill was Nov 12: this filing is late by days
        ingest(pg["APP"], dumps(seal(full()["pending"], inst)), home=temp_home)
    rv = rules.add(pg["APP"], {**GOOD_RULES, "min_sample": 1, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}, note="test example")
    asof = U(2026, 12, 8, 22, 0)
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=asof, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=asof, instance_id=inst)
    with connect(pg["RO"]) as q:
        assert q.execute("SELECT count(*) FROM registrar.counted_outcomes c JOIN registrar.lineages l ON l.id=c.lineage_id "
                         "WHERE l.instance_id=%s AND c.rule_version=%s", (inst, rv)).fetchone()[0] > 0
    rec = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, replay_mode="live_forward")
    assert rec["cohorts"] == []
    assert rec["not_live_forward_excluded"] > 0


def test_every_registrar_identity_table_has_the_identity_guard(pg):
    with connect(pg["RO"]) as c:
        missing = c.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid "
            "WHERE n.nspname='registrar' AND c.relkind='r' AND a.attidentity='a' AND NOT a.attisdropped AND NOT EXISTS "
            "(SELECT 1 FROM pg_trigger t WHERE t.tgrelid=c.oid AND t.tgname='no_manual_id')").fetchall()
    assert missing == []
