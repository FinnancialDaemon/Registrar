"""Review 2026-11-18 (migration 0023): the verdict guard, one verdict per filing and per (version, round), the view's server-side
cut, the held-verdict label of legacy rows, round = max + 1 per version, and the DB clock for the future-date refusals."""
import copy
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from psycopg import errors

from conftest import connect
from registrar import bundle, clock, doctor, gate, rules, track
from registrar.filing import ingest
from s4_helpers import (CLOCK_INGEST, FakePrices, add_rules, backdate_verdicts, dumps, full, market, row, seal)

pytestmark = pytest.mark.postgres
U = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
GOOD = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5], "adjustment": "as_traded",
        "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}
INS = ("INSERT INTO registrar.counsel_verdicts (version_id, filing_id, round, at, verdict, model, vendor, content_hash) "
       "VALUES (%s,%s,%s,now(),'approve','m','v',repeat('a',64))")


def run(pg, home, rows, inst, at=CLOCK_INGEST, db_clock=False):
    with clock.frozen(at, db_clock=db_clock):
        return ingest(pg["APP"], dumps(seal(rows, inst)), home=home)


def q(pg, sql, *args, who="RO"):
    with connect(pg[who]) as c:
        return c.execute(sql, args).fetchall()


def ids(pg, inst, outbox, thesis_version=None):
    fid = q(pg, "SELECT id FROM registrar.filings WHERE instance_id=%s AND outbox_id=%s", inst, outbox)[0][0]
    vid = q(pg, "SELECT v.id FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id "
                "WHERE l.instance_id=%s AND l.source_thesis_id=%s AND v.version=%s", inst, *thesis_version)[0][0] if thesis_version else None
    return fid, vid


@pytest.fixture
def held(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    assert [h[0] for h in run(pg, temp_home, [row(3)], inst).held] == [3]
    run(pg, temp_home, [row(i) for i in range(1, 16)], inst)
    return inst


# ------------------------------------------------------------------------------------------------ 1: the guard
@pytest.mark.parametrize("who", ["APP", "RELEASE"])
def test_a_verdict_for_a_held_filing_without_a_release_is_refused_by_the_database(pg, held, who):
    fid, vid = ids(pg, held, 3, (1, 1))
    with connect(pg[who]) as c, pytest.raises(errors.RaiseException, match="held"):
        c.execute(INS, (vid, fid, 1))
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts WHERE filing_id=%s", fid)[0][0] == 0


def test_a_verdict_must_belong_to_a_counsel_verdict_filing_of_the_same_thesis(pg, held):
    lifecycle_fid, vid1 = ids(pg, held, 2, (1, 1))
    other_fid, _ = ids(pg, held, 13, (2, 1))
    with connect(pg["APP"]) as c:
        with pytest.raises(errors.RaiseException, match="counsel_verdict"):
            c.execute(INS, (vid1, lifecycle_fid, 1))
        with pytest.raises(errors.RaiseException, match="thesis"):
            c.execute(INS, (vid1, other_fid, 1))


def test_one_verdict_per_filing_and_one_round_per_version(pg, held):
    fid7, vid2 = ids(pg, held, 7, (1, 2))
    with connect(pg["APP"]) as c, pytest.raises(errors.UniqueViolation):
        c.execute(INS, (vid2, fid7, 2))                                  # a second verdict from the same filing
    # a distinct verdict filing of the same thesis, same (version, round): the owner adds the filing row only to reach the constraint
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        nf = o.execute("INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, kind, source_thesis_id, row_hash, status) "
                       "VALUES (%s, 990, repeat('b',64), 'counsel_verdict', 1, repeat('c',64), 'applied') RETURNING id", (held,)).fetchone()[0]
    with connect(pg["APP"]) as c, pytest.raises(errors.UniqueViolation):
        c.execute(INS, (vid2, nf, 1))                                    # round 1 of version 2 exists already


def test_the_legitimate_paths_still_work_and_the_release_path_needs_its_row(pg, held):
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", held)[0][0] == 2
    gate.release(pg["RELEASE"], held, 3, "Ana", "reviewed")
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", held)[0][0] == 3


def test_doctor_checks_the_guard_and_the_unique_indexes(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    res = {r.name: r for r in doctor.run()}
    assert res["verdict guard"].status == "OK"
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        o.execute("ALTER TABLE registrar.counsel_verdicts DISABLE TRIGGER verdict_needs_applied_filing")
        try:
            assert {r.name: r for r in doctor.run()}["verdict guard"].status == "FAIL"
        finally:
            o.execute("ALTER TABLE registrar.counsel_verdicts ENABLE TRIGGER verdict_needs_applied_filing")
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        o.execute("ALTER INDEX registrar.counsel_verdicts_one_per_filing RENAME TO tmp_gone")
        try:
            assert {r.name: r for r in doctor.run()}["verdict guard"].status == "FAIL"
        finally:
            o.execute("ALTER INDEX registrar.tmp_gone RENAME TO counsel_verdicts_one_per_filing")


# ------------------------------------------------------------------------------------------------ 6: round
def test_round_is_max_plus_one_per_version_even_when_a_held_row_is_released_late(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    run(pg, temp_home, [row(3)], inst)                                   # held, outbox 3
    extra = row(3); extra["id"] = 30; extra["payload"] = {**extra["payload"], "verdict": "approve"}
    run(pg, temp_home, [row(i) for i in range(1, 16)] + [extra], inst)  # outbox 30: applied now, round 1 of v1
    gate.release(pg["RELEASE"], inst, 3, "Ana", "late")                  # the old count(outbox_id < 3) would give round 1 again
    got = q(pg, "SELECT f.outbox_id, c.round FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id "
                "JOIN registrar.thesis_versions v ON v.id=c.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                "WHERE l.instance_id=%s AND l.source_thesis_id=1 ORDER BY f.outbox_id", inst)
    assert got == [(3, 2), (7, 1), (30, 1)]                              # per version: v1 has rounds 1 (outbox 30) and 2 (outbox 3); v2 round 1


# ------------------------------------------------------------------------------------------------ 3: legacy held label
def test_held_verdicts_label_a_legacy_auto_applied_row(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    run(pg, temp_home, [row(3)], inst)
    fid = q(pg, "SELECT id FROM registrar.filings WHERE instance_id=%s AND outbox_id=3", inst)[0][0]
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:             # what the pre-0021 retry left: an event, no release row
        o.execute("INSERT INTO registrar.filing_events (filing_id, at, status, reason) VALUES (%s, now(), 'applied', 'auto')", (fid,))
    with connect(pg["RO"]) as c:
        h = gate.held_verdicts(c, inst)
    assert len(h) == 1 and h[0]["released_by"] == "applied before 0021 (auto)" and h[0]["released_at"] is not None
    rep = gate.Report(1, U(2026, 1, 1), "r", 1, None, held=h)
    assert "applied before 0021 (auto)" in gate.format_report(rep) and "HELD" not in gate.format_report(rep)


# ------------------------------------------------------------------------------------------------ 4: view cut
def timing(pg, inst, rv):
    return sorted(q(pg, "SELECT v.version, c.verdict, t.before_outcome FROM registrar.verdict_timing t JOIN registrar.counsel_verdicts c ON c.id=t.verdict_id "
                        "JOIN registrar.thesis_versions v ON v.id=c.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                        "WHERE l.instance_id=%s AND t.rule_version=%s", inst, rv))


def tk(pg, inst, rv):
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=U(2026, 12, 8, 22, 0), instance_id=inst)


def test_a_verdict_with_a_client_claimed_early_time_but_a_late_server_ingest_is_not_before_outcome(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    run(pg, temp_home, full()["pending"], inst)                           # the claimed `at` is Nov 10, the server stamps real now (after the cutoff)
    rv = rules.add(pg["APP"], GOOD, note="t")
    tk(pg, inst, rv)
    assert {t[2] for t in timing(pg, inst, rv)} == {False}
    backdate_verdicts(pg["OWNER"], inst, U(2026, 11, 10, 20, 0))          # as if it had been ingested on time
    assert {t[2] for t in timing(pg, inst, rv)} == {True}


def test_a_released_verdict_counts_from_its_release_time(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    run(pg, temp_home, [row(3)], inst)
    run(pg, temp_home, [row(i) for i in range(1, 16)], inst)
    gate.release(pg["RELEASE"], inst, 3, "Ana", "late release")            # release ingest_time = real now
    rv = rules.add(pg["APP"], GOOD, note="t")
    tk(pg, inst, rv)
    backdate_verdicts(pg["OWNER"], inst, U(2026, 11, 10, 20, 0))          # the verdict row looks early; the release row cannot be moved
    got = {(t[0], t[1]): t[2] for t in timing(pg, inst, rv)}
    assert got[(1, "require_changes")] is False and got[(1, "reject")] is True


# ------------------------------------------------------------------------------------------------ 7: the DB clock
def test_a_verdict_dated_after_the_database_clock_is_refused_even_if_the_client_clock_agrees(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    r = row(3); r["at"] = "2030-01-01T00:00:00Z"; r["payload"] = {**r["payload"], "at": "2030-01-01T00:00:00Z"}
    with pytest.raises(bundle.BundleRefused, match="clock"):
        run(pg, temp_home, [row(i) for i in range(1, 3)] + [r], inst, at=U(2031, 1, 1), db_clock=True)


def test_a_freeze_dated_after_the_database_clock_is_refused(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    r = row(1); r["payload"] = {**r["payload"], "frozen_at": "2030-01-01T00:00:00Z"}
    with pytest.raises(bundle.BundleRefused, match="clock"):
        run(pg, temp_home, [r], inst, at=U(2031, 1, 1), db_clock=True)
