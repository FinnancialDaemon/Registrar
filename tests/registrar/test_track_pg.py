"""The shadow tracker on real Postgres: tracking, outcomes, reruns, job_runs, verdict timing, counting once."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from conftest import connect
from registrar import clock, lineage, rules, track
from registrar.filing import ingest
from s4_helpers import backdate_verdicts, CLOCK_INGEST, FakePrices, add_rules, dumps, flat, full, market, reseal_row, row, seal, sessions

pytestmark = pytest.mark.postgres
GOOD = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5], "adjustment": "as_traded", "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}
U = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


@pytest.fixture(autouse=True)
def _provenance_rule(pg):
    add_rules(pg["APP"])      # S6: stated explicitly (off); these tests are not about provenance


@pytest.fixture
def world(pg, temp_home):
    """A fresh instance with the whole fixture ingested before the first session, plus a fresh rule version."""
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal(full()["pending"], inst)), home=temp_home)
    rv = rules.add(pg["APP"], GOOD, note="test example, not a recommendation")
    return pg, inst, rv


def tk(pg, inst, rv, prices, at, **kw):
    return track.run_track(pg["APP"], prices, rule_version=rv, now=at, instance_id=inst, **kw)


def versions(pg, inst, rv):
    """{(thesis, version): current tracking row as a dict}"""
    rows = q(pg, "SELECT l.source_thesis_id, v.version, t.status, t.label, t.barrier, t.entry_date, t.entry_price, t.exit_date, t.exit_price, "
                 "t.metric_value, t.adjustment, t.bars_asof, t.id FROM registrar.current_tracking t JOIN registrar.sim_orders s ON s.id=t.sim_order_id "
                 "JOIN registrar.thesis_versions v ON v.id=s.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                 "WHERE l.instance_id=%s AND t.rule_version=%s", inst, rv)
    keys = "thesis version status label barrier entry_date entry_price exit_date exit_price metric adjustment bars_asof id".split()
    return {(r[0], r[1]): dict(zip(keys, r)) for r in rows}


def test_first_pass_before_the_entry_fill_is_pending_and_plan_ref_is_stored(world):
    pg, inst, rv = world
    res = tk(pg, inst, rv, FakePrices(market()), U(2026, 11, 11, 22, 0))
    cur = versions(pg, inst, rv)
    assert set(cur) == {(1, 1), (1, 2), (2, 1)}
    # Nov 11 close 191 >= 190 makes the close_above entry true; the fill is the NEXT open, which is not in the bars yet
    assert cur[(1, 1)]["status"] == "pending" and cur[(1, 1)]["label"] == "pending"
    refs = q(pg, "SELECT p.price, p.session_date FROM registrar.plan_refs p JOIN registrar.thesis_versions v ON v.id=p.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND v.version=1 AND l.source_thesis_id=1", inst)
    assert [(float(a), str(b)) for a, b in refs] == [(188.0, "2026-11-09")]       # as_of 09:00 ET Nov 10: the last complete close is Nov 9
    assert res["written"] == 3 and res["errors"] == 0
    assert q(pg, "SELECT count(*) FROM registrar.outcomes o JOIN registrar.thesis_versions v ON v.id=o.version_id JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0] == 0


def test_rerun_with_unchanged_result_adds_nothing(world):
    pg, inst, rv = world
    p = FakePrices(market())
    tk(pg, inst, rv, p, U(2026, 11, 11, 22, 0))
    n = q(pg, "SELECT count(*) FROM registrar.tracking t JOIN registrar.sim_orders s ON s.id=t.sim_order_id JOIN registrar.thesis_versions v ON v.id=s.version_id "
              "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0]
    res = tk(pg, inst, rv, p, U(2026, 11, 11, 22, 0), rerun=True)
    assert res["written"] == 0 and res["unchanged"] == 3
    assert q(pg, "SELECT count(*) FROM registrar.tracking t JOIN registrar.sim_orders s ON s.id=t.sim_order_id JOIN registrar.thesis_versions v ON v.id=s.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0] == n == 3


def test_full_run_grades_every_version_hand_computed(world):
    pg, inst, rv = world
    prices = FakePrices(market())
    tk(pg, inst, rv, prices, U(2026, 11, 11, 22, 0))
    tk(pg, inst, rv, prices, U(2026, 12, 8, 22, 0))
    cur = versions(pg, inst, rv)
    v1, v2, u1 = cur[(1, 1)], cur[(1, 2)], cur[(2, 1)]
    # v1: entry fill = Nov 12 open 192 (close_above fills at the next open); target price_above 205 touched Nov 17 (high 206, open 200) -> 205
    assert (v1["status"], v1["barrier"], str(v1["entry_date"]), float(v1["entry_price"])) == ("closed", "target", "2026-11-12", 192.0)
    assert (str(v1["exit_date"]), float(v1["exit_price"])) == ("2026-11-17", 205.0)
    # label (excess_return, window 10, SOXX flat): close of the 10th session after entry (Nov 27) = 205 -> (205-192)/192 = 6.770833 % >= 2 -> hit
    assert v1["label"] == "hit" and float(v1["metric"]) == pytest.approx(6.770833, abs=1e-6)
    # v2 (target 215 never touched): time barrier = 14 calendar days after Nov 12 = Nov 26 (holiday) -> close of Nov 25
    assert (v2["status"], v2["barrier"], str(v2["exit_date"])) == ("closed", "time", "2026-11-25") and v2["label"] == "hit"
    # the user's short AAPL never trades below 200 inside 5 sessions
    assert (u1["status"], u1["label"]) == ("not_triggered", "not_triggered")
    assert {c["adjustment"] for c in cur.values()} == {"as_traded"}
    # pending -> final: the old pending row is still there (history), the current one is the new row
    assert q(pg, "SELECT count(*) FROM registrar.tracking t JOIN registrar.sim_orders s ON s.id=t.sim_order_id JOIN registrar.thesis_versions v ON v.id=s.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND l.source_thesis_id=1 AND v.version=1", inst)[0][0] == 2
    # the benchmark was fetched for the excess return
    assert "SOXX" in {c[0] for c in prices.calls}


def test_settled_versions_are_skipped_unless_rerun(world):
    pg, inst, rv = world
    prices = FakePrices(market())
    tk(pg, inst, rv, prices, U(2026, 12, 8, 22, 0))
    again = tk(pg, inst, rv, prices, U(2026, 12, 8, 22, 0))
    assert again["settled_skipped"] == 3 and again["written"] == 0


def test_revised_bars_make_new_rows_never_overwrite(world):
    pg, inst, rv = world
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    before = versions(pg, inst, rv)[(1, 1)]
    mk = market()
    from labelling import bar
    mk["NVDA"] = [bar(b.date, b.open, 204, b.low, 204) if b.date.isoformat() == "2026-11-17" else b for b in mk["NVDA"]]   # revised: the Nov 17 high was 204
    res = tk(pg, inst, rv, FakePrices(mk), U(2026, 12, 9, 22, 0), rerun=True)
    assert res["written"] >= 1
    after = versions(pg, inst, rv)[(1, 1)]
    assert after["id"] != before["id"] and str(after["exit_date"]) == "2026-11-18"     # touched 205 on Nov 18 instead
    old = q(pg, "SELECT status, barrier, exit_date FROM registrar.tracking WHERE id=%s", before["id"])[0]
    assert (old[0], old[1], str(old[2])) == ("closed", "target", "2026-11-17")          # the first result is untouched
    assert after["bars_asof"] != "" and after["adjustment"] == "as_traded"
    # the label rerun appends a new outcome row too
    track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 9, 22, 0), instance_id=inst)
    assert q(pg, "SELECT count(*) FROM registrar.outcomes o JOIN registrar.thesis_versions v ON v.id=o.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                 "WHERE l.instance_id=%s AND l.source_thesis_id=1 AND v.version=1", inst)[0][0] == 1


def test_label_writes_final_labels_only_and_is_idempotent(world):
    pg, inst, rv = world
    tk(pg, inst, rv, FakePrices(market()), U(2026, 11, 11, 22, 0))
    r0 = track.run_label(pg["APP"], rule_version=rv, now=U(2026, 11, 12, 1, 0), instance_id=inst)
    assert r0["written"] == 0 and r0["pending"] == 3
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    r1 = track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 8, 23, 0), instance_id=inst)
    assert r1["written"] == 3
    r2 = track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 8, 23, 5), instance_id=inst)
    assert r2["written"] == 0 and r2["unchanged"] == 3
    rows = q(pg, "SELECT l.source_thesis_id, v.version, o.label, o.adjustment FROM registrar.outcomes o JOIN registrar.thesis_versions v ON v.id=o.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND o.rule_version=%s ORDER BY 1,2", inst, rv)
    assert rows == [(1, 1, "hit", "as_traded"), (1, 2, "hit", "as_traded"), (2, 1, "not_triggered", "as_traded")]


def test_jobs_write_job_runs(world):
    pg, inst, rv = world
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 8, 23, 0), instance_id=inst)
    jobs = q(pg, "SELECT job, status, detail FROM registrar.job_runs WHERE detail->>'instance_id'=%s ORDER BY id", inst)
    assert [j[0] for j in jobs] == ["track", "label"] and all(j[1] == "ok" for j in jobs)
    assert jobs[0][2]["written"] == 3 and jobs[0][2]["rule_version"] == rv


def test_source_failure_is_partial_and_writes_nothing_wrong(world):
    pg, inst, rv = world

    class Broken(FakePrices):
        def series(self, symbol, start, asof):
            if symbol == "AAPL":
                raise ConnectionError("feeder down")
            return super().series(symbol, start, asof)

    res = tk(pg, inst, rv, Broken(market()), U(2026, 12, 8, 22, 0))
    assert res["errors"] == 1 and res["written"] == 2
    st = q(pg, "SELECT status FROM registrar.job_runs WHERE detail->>'instance_id'=%s AND job='track'", inst)
    assert st == [("partial",)]
    assert (2, 1) not in versions(pg, inst, rv)


class Rejecting(FakePrices):
    """The market, with the named dates of one symbol reported as impossible (left out of the bars)."""

    def __init__(self, data, symbol, pick):
        super().__init__(data)
        self.symbol, self.pick = symbol, pick

    def series(self, symbol, start, asof):
        s = super().series(symbol, start, asof)
        if symbol == self.symbol:
            gone = self.pick(sorted(b.date for b in s.bars))
            s.bars = [b for b in s.bars if b.date not in gone]
            s.rejected = sorted(gone)
        return s


def _as_of_dates(pg, inst, subject):
    return [r[0].astimezone(timezone.utc).date() for r in q(
        pg, "SELECT v.as_of FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id "
            "WHERE l.instance_id=%s AND v.subject=%s", inst, subject)]


def test_an_impossible_bar_older_than_the_reference_price_is_skipped_and_noted(world):
    pg, inst, rv = world
    prices = Rejecting(market(), "AAPL", lambda days: [days[0] - timedelta(days=7)])      # a week before every reference bar
    res = tk(pg, inst, rv, prices, U(2026, 12, 8, 22, 0))
    assert res["errors"] == 0 and res["written"] == 3
    assert res["skipped_bars"] == [f"AAPL {prices.pick(sorted(b.date for b in market()['AAPL']))[0].isoformat()}"]
    detail = q(pg, "SELECT detail FROM registrar.job_runs WHERE detail->>'instance_id'=%s AND job='track'", inst)[0][0]
    assert detail["skipped_bars"] == res["skipped_bars"]


@pytest.mark.parametrize("which", ["the reference bar", "a later bar"])
def test_an_impossible_bar_that_grading_would_use_still_stops_that_version(world, which):
    pg, inst, rv = world
    first_as_of = min(_as_of_dates(pg, inst, "AAPL"))

    def pick(days):
        before = [d for d in days if d < first_as_of]
        return [before[-1]] if which == "the reference bar" else [days[-1]]

    res = tk(pg, inst, rv, Rejecting(market(), "AAPL", pick), U(2026, 12, 8, 22, 0))
    assert res["errors"] == 1 and res["written"] == 2
    assert (2, 1) not in versions(pg, inst, rv)
    errors = q(pg, "SELECT detail->'errors_sample' FROM registrar.job_runs WHERE detail->>'instance_id'=%s AND job='track'", inst)[0][0]
    assert "malformed bar for AAPL" in errors[0]


def test_delisted_with_no_bars_is_no_data_and_labelled(world):
    pg, inst, rv = world
    data = market(); data.pop("AAPL")
    tk(pg, inst, rv, FakePrices(data, delisted={"AAPL"}), U(2026, 12, 8, 22, 0))
    assert versions(pg, inst, rv)[(2, 1)]["label"] == "no_data"
    track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 8, 23, 0), instance_id=inst)
    assert q(pg, "SELECT o.label FROM registrar.outcomes o JOIN registrar.thesis_versions v ON v.id=o.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                 "WHERE l.instance_id=%s AND l.source_thesis_id=2", inst) == [("no_data",)]


def test_unknown_rule_version_is_a_clear_failure(world):
    pg, inst, rv = world
    with pytest.raises(rules.NoRules):
        track.run_track(pg["APP"], FakePrices(market()), rule_version=999999, now=U(2026, 12, 8, 22, 0), instance_id=inst)


# ---------------------------------------------------------------------------------------- verdict before outcome
def timing(pg, inst, rv):
    return sorted(q(pg, "SELECT v.version, c.verdict, t.before_outcome FROM registrar.verdict_timing t JOIN registrar.counsel_verdicts c ON c.id=t.verdict_id "
                        "JOIN registrar.thesis_versions v ON v.id=c.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                        "WHERE l.instance_id=%s AND t.rule_version=%s", inst, rv))


def test_verdicts_stored_before_the_entry_are_before_outcome(world):
    pg, inst, rv = world
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    backdate_verdicts(pg["OWNER"], inst, U(2026, 11, 10, 20, 0))      # the server stamps real time; the fixtures live in November 2026
    # entry session opens Nov 12 09:30 ET; every verdict (Nov 10) is earlier. The user idea never triggered: cutoff = close of the 5th session
    assert timing(pg, inst, rv) == sorted([(1, "require_changes", True), (2, "approve", True), (1, "reject", True)])


def test_a_verdict_stored_after_the_entry_is_flagged_after_outcome(pg, temp_home):
    inst = "an-" + uuid.uuid4().hex
    rs = full()["pending"]
    late = next(r for r in rs if r["id"] == 7)
    late["payload"]["at"] = "2026-11-20T15:00:00Z"; late["at"] = "2026-11-20T15:00:00Z"      # approve arrives after the Nov 12 entry
    with clock.frozen(U(2026, 11, 21, 12, 0)):
        ingest(pg["APP"], dumps(seal(rs, inst)), home=temp_home)
    rv = rules.add(pg["APP"], GOOD, note="t")
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    backdate_verdicts(pg["OWNER"], inst, U(2026, 11, 10, 20, 0))
    got = {(r[0], r[1]): r[2] for r in q(
        pg, "SELECT v.version, c.verdict, t.before_outcome FROM registrar.verdict_timing t JOIN registrar.counsel_verdicts c ON c.id=t.verdict_id "
            "JOIN registrar.thesis_versions v ON v.id=c.version_id JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND t.rule_version=%s", inst, rv)}
    assert got[(2, "approve")] is False and got[(1, "require_changes")] is True
    # stored anyway: dissent and late approvals are never dropped
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", inst)[0][0] == 3


# ------------------------------------------------------------------------------------------- counting once, origin
def test_each_lineage_is_counted_once_by_its_representative_version(world):
    pg, inst, rv = world
    tk(pg, inst, rv, FakePrices(market()), U(2026, 12, 8, 22, 0))
    track.run_label(pg["APP"], rule_version=rv, now=U(2026, 12, 8, 23, 0), instance_id=inst)
    rep = {(r[0], r[1]): (r[2], r[3]) for r in q(pg, "SELECT source_thesis_id, origin, basis, counted FROM registrar.lineage_rep WHERE instance_id=%s", inst)}
    assert rep == {(1, "analyst"): ("approved", True), (2, "user"): ("final_verdict", True)}
    rows = lineage.counted_outcomes(pg["RO"], instance_id=inst, rule_version=rv)
    assert len(rows) == 2                                           # three versions filed, two lineages counted
    by = {r["origin"]: r for r in rows}
    assert by["analyst"]["label"] == "hit" and by["user"]["label"] == "not_triggered"
    assert [r["origin"] for r in lineage.counted_outcomes(pg["RO"], instance_id=inst, rule_version=rv, origin="user")] == ["user"]
    # the representative of lineage 1 is version 2 (the approved one), not version 1
    assert q(pg, "SELECT v.version FROM registrar.counted_outcomes c JOIN registrar.thesis_versions v ON v.id=c.version_id JOIN registrar.lineages l ON l.id=c.lineage_id "
                 "WHERE l.instance_id=%s AND l.source_thesis_id=1", inst) == [(2,)]


def test_pending_counsel_and_withdrawn_without_verdict(pg, temp_home):
    inst = "an-" + uuid.uuid4().hex
    wd = row(2); wd["id"] = 3; wd["payload"].update(to_state="withdrawn", from_state="submitted_to_counsel", note="")
    # lineage 1: frozen, never judged, then withdrawn; lineage 2: frozen, nothing else
    rs = [row(1), row(2), wd, {**row(11), "id": 11}]
    with clock.frozen(U(2026, 11, 11, 8, 0)):
        ingest(pg["APP"], dumps(seal(rs, inst)), home=temp_home)
    rep = {r[0]: (r[1], r[2]) for r in q(pg, "SELECT source_thesis_id, basis, counted FROM registrar.lineage_rep WHERE instance_id=%s", inst)}
    assert rep == {1: ("no_verdict_withdrawn", True), 2: ("pending_counsel", False)}
