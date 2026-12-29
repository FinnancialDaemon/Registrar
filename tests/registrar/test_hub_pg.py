"""Registrar-Hub on a real Postgres (a separate plane=hub database, see conftest `hub_pg`): schema and plane, append-only, ingest,
late-filing guard, visibility, tracking and idea grades. Tests first (registrar-hub.md section 10)."""
import json
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, hub_ingest, hub_settings, hub_track, plane
from registrar import migrate as M
from registrar.cli import main

import hub_helpers as H

pytestmark = pytest.mark.postgres

HUB_TABLES = ("idea", "draft", "verdict", "thesis_version", "thesis_event", "outcome", "idea_grade", "rejection", "gate_snapshot", "hub_settings")


@pytest.fixture()
def hub(hub_pg, tmp_path):
    """A freshly migrated, empty hub database for each test; returns (dsns, desk directory)."""
    with connect(hub_pg["OWNER"]) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    M.migrate(hub_pg["OWNER"], "hub")
    plane.use("hub")
    return hub_pg, tmp_path / "desk"


def configure(dsns, lag=2, symbol="SPY"):
    if lag is not None:
        hub_settings.set_value(dsns["OWNER"], "max_filing_lag_sessions", str(lag))
    if symbol is not None:
        hub_settings.set_value(dsns["OWNER"], "calendar_symbol", symbol)


def run_ingest(dsns, desk, at=H.RECEIVED, cal=None):
    with clock.frozen(at):
        return hub_ingest.ingest_dir(dsns["FILER"], desk, cal or H.calendar(), now=at)


def q(dsn, sql, *a):
    with connect(dsn) as c:
        return c.execute(sql, a).fetchall()


# ------------------------------------------------------------------------------------------------ plane and schema
def test_hub_database_has_hub_tables_and_no_money_tables(hub):
    d, _ = hub
    names = {r[0] for r in q(d["RO"], "SELECT table_name FROM information_schema.tables WHERE table_schema='registrar'")} | \
            {r[0] for r in q(d["OWNER"], "SELECT table_name FROM information_schema.tables WHERE table_schema='registrar'")}
    assert set(HUB_TABLES) <= names
    assert not {"real_fills", "real_fill_voids", "active_real_fills"} & names
    assert q(d["OWNER"], "SELECT value FROM registrar.meta WHERE key='plane'") == [("hub",)]
    assert 24 not in {r[0] for r in q(d["OWNER"], "SELECT version FROM registrar.schema_migrations")}
    assert M.migrate(d["OWNER"], "hub") == []


def test_a_database_refuses_the_other_plane(hub, hub_pg):
    d, _ = hub
    with pytest.raises(plane.PlaneRefused, match="plane=hub"):
        M.migrate(d["OWNER"], "registrar")
    plane.use("registrar")
    with psycopg.connect(d["APP"]) as c, pytest.raises(plane.PlaneRefused):
        plane.verify(c)
    plane.use("hub")
    with psycopg.connect(d["APP"]) as c:
        plane.verify(c)


def test_registrar_plane_database_has_no_hub_tables_and_records_its_plane(pg):
    names = {r[0] for r in q(pg["OWNER"], "SELECT table_name FROM information_schema.tables WHERE table_schema='registrar'")}
    assert "real_fills" in names and not set(HUB_TABLES) - {"hub_settings"} & names and "idea" not in names
    assert q(pg["OWNER"], "SELECT value FROM registrar.meta WHERE key='plane'") == [("registrar",)]


def test_a_legacy_database_cannot_become_a_hub(hub_pg, monkeypatch):
    with connect(hub_pg["OWNER"]) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    every = M.available()
    with monkeypatch.context() as m:
        m.setattr(M, "available", lambda plane="registrar": [x for x in every if x[0] <= 26])
        M.migrate(hub_pg["OWNER"], "registrar")                    # a pre-0027 database
    with pytest.raises(plane.PlaneRefused, match="plane=registrar"):
        M.migrate(hub_pg["OWNER"], "hub")
    assert M.migrate(hub_pg["OWNER"], "registrar") == [27]
    assert q(hub_pg["OWNER"], "SELECT value FROM registrar.meta WHERE key='plane'") == [("registrar",)]
    with connect(hub_pg["OWNER"]) as c:
        c.execute("DROP SCHEMA registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")


def test_the_plane_record_cannot_be_changed_or_written_by_the_app_role(hub):
    d, _ = hub
    with connect(d["APP"]) as c:
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.meta (key, value) VALUES ('x', 'y')")
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("UPDATE registrar.meta SET value='registrar'")


def test_cli_money_commands_are_refused_on_a_hub_database(hub, monkeypatch, capsys):
    d, _ = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    for argv in (["order", "list"], ["report", "weekly"], ["gate", "show"]):
        assert main(["--plane", "hub", *argv]) == 1
        assert "refused: plane=hub" in capsys.readouterr().out
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    assert main(["order", "list"]) == 1                              # personal plane against a hub database
    assert "belongs to plane=hub" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ ingest
def test_ingest_stores_idea_draft_verdict_thesis_and_events(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make())
    r = run_ingest(d, desk)
    assert [x.result for x in r] == ["ingested"]
    assert q(d["OWNER"], "SELECT origin, symbol, benchmark, visibility, received_at FROM registrar.idea") == [("system", "XYZ", "SPY", "public", H.RECEIVED)]
    assert q(d["OWNER"], "SELECT n FROM registrar.draft") == [(1,)] and q(d["OWNER"], "SELECT verdict FROM registrar.verdict") == [("approve",)]
    assert [x[0] for x in q(d["OWNER"], "SELECT kind FROM registrar.thesis_event ORDER BY event_id")] == ["filed", "published"]
    ev, body = q(d["OWNER"], "SELECT t.evidence, dr.body FROM registrar.thesis_version t JOIN registrar.draft dr USING (draft_id)")[0]
    assert ev == [{"ref": "https://server/v1/bars/XYZ"}]                     # references only: no note, no quote
    assert body["evidence"][0]["note"] == "model note"                       # the model's note lives in the draft, which is model-authored text
    assert "quote" not in json.dumps(q(d["OWNER"], "SELECT to_jsonb(t) FROM registrar.thesis_version t"))
    receipt = json.loads(next((desk / "receipts").glob("*.receipt")).read_text())
    assert receipt["result"] == "ingested" and receipt["bundle_sha256"] == H.HB.sha256_obj(H.make())
    assert q(d["OWNER"], "SELECT status FROM registrar.job_runs WHERE job='hub_ingest'") == [("ok",)]


def test_unapproved_thesis_is_filed_not_published(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(verdict="reject"))
    run_ingest(d, desk)
    assert [x[0] for x in q(d["OWNER"], "SELECT kind FROM registrar.thesis_event")] == ["filed"]
    assert q(d["OWNER"], "SELECT visibility FROM registrar.idea") == [("public",)]       # a system rejection is public


def test_a_bundle_is_ingested_once_and_a_crash_between_commit_and_receipt_leaves_one_record(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make())
    run_ingest(d, desk)
    assert run_ingest(d, desk) == []                                          # receipted: not offered again
    for p in (desk / "receipts").iterdir():
        p.unlink()                                                            # the crash: committed, no receipt
    r = run_ingest(d, desk)
    assert [x.result for x in r] == ["duplicate"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(1,)] and q(d["OWNER"], "SELECT count(*) FROM registrar.thesis_event") == [(2,)]
    assert json.loads(next((desk / "receipts").glob("*.receipt")).read_text())["result"] == "duplicate"
    H.write(desk, H.make(), name="run1-2")                                    # the same bytes again under another name
    for p in (desk / "receipts").iterdir():
        p.unlink()
    assert {x.result for x in run_ingest(d, desk)} == {"duplicate"}
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(1,)]


def test_tampered_bundle_is_a_rejected_envelope_receipt(hub):
    d, desk = hub
    configure(d)
    p = H.write(desk, H.make())
    data = json.loads(p.read_text())
    data["bundle"]["idea"]["symbol"] = "ABC"
    p.write_text(json.dumps(data))
    r = run_ingest(d, desk)
    assert [x.result for x in r] == ["rejected:envelope"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)]
    assert q(d["OWNER"], "SELECT reason FROM registrar.rejection")[0][0].startswith("envelope:")
    assert json.loads(next((desk / "receipts").glob("*.receipt")).read_text())["result"] == "rejected:envelope"
    assert run_ingest(d, desk) == []                                          # receipted, and no second rejection row
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.rejection") == [(1,)]


def test_model_supplied_derived_field_is_a_recorded_rejection(hub):
    d, desk = hub
    configure(d)
    b = H.make()
    b["drafts"][0]["body"]["plan"]["risk_reward"] = "2"
    b["thesis"]["plan"]["risk_reward"] = "2"
    H.write(desk, b)
    assert [x.result for x in run_ingest(d, desk)] == ["rejected:derived"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)]


def test_a_conflicting_id_is_a_rejection_not_a_partial_write(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make())
    run_ingest(d, desk)
    other = H.make(verdict="reject")                  # same idea_id, another bundle
    H.write(desk, other, name="run1-2")
    assert [x.result for x in run_ingest(d, desk)] == ["rejected:conflict"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.verdict") == [(1,)]


def test_unset_max_filing_lag_refuses_everything_and_says_why(hub):
    d, desk = hub
    configure(d, lag=None, symbol=None)
    H.write(desk, H.make())
    with pytest.raises(hub_settings.SettingMissing, match="max_filing_lag_sessions"):
        run_ingest(d, desk)
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)] and q(d["OWNER"], "SELECT count(*) FROM registrar.rejection") == [(0,)]
    assert not (desk / "receipts").exists()
    configure(d, lag=2, symbol=None)                                           # the lag is set now; the calendar symbol is still not
    with pytest.raises(hub_settings.SettingMissing, match="calendar_symbol"):
        run_ingest(d, desk)


def test_cli_refuses_with_the_reason_when_the_lag_is_unset(hub, monkeypatch, capsys):
    d, desk = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_FILER_DSN", d["FILER"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    monkeypatch.setenv("REGISTRAR_OWNER_DSN", d["OWNER"])
    H.write(desk, H.make())
    assert main(["--plane", "hub", "ingest", "--desk", str(desk)], source=H.FakePrices(H.market())) == 1
    out = capsys.readouterr().out
    assert "max_filing_lag_sessions is not set" in out and "settings set" in out
    assert main(["--plane", "hub", "settings", "set", "max_filing_lag_sessions", "2"]) == 0
    assert main(["--plane", "hub", "settings", "set", "calendar_symbol", "SPY"]) == 0
    assert main(["--plane", "hub", "settings", "show"]) == 0
    assert "max_filing_lag_sessions = 2" in capsys.readouterr().out
    assert main(["--plane", "hub", "settings", "set", "max_filing_lag_sessions", "-1"]) == 1


def test_late_filing_is_a_recorded_rejection(hub):
    d, desk = hub
    configure(d, lag=2)
    H.write(desk, H.make())
    late = datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc)                    # 4 sessions after bars_as_of
    r = run_ingest(d, desk, at=late)
    assert [x.result for x in r] == ["rejected:late_filing"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)]
    reason = q(d["OWNER"], "SELECT reason FROM registrar.rejection")[0][0]
    assert "4 sessions" in reason and "max_filing_lag_sessions=2" in reason
    # exactly at the limit is accepted: 3 sessions late with lag 3
    configure(d, lag=3)
    p = H.write(desk, H.make(idea_id="idea-2"), name="run1-2")
    ok = run_ingest(d, desk, at=datetime(2026, 3, 6, 12, 0, tzinfo=timezone.utc))   # 03-03, 03-04, 03-05 opened: 3 sessions
    assert [x.result for x in ok] == ["ingested"] and p.exists()


def test_bars_as_of_in_the_future_is_rejected(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(bars_as_of="2026-03-04T21:00:00Z"))
    assert [x.result for x in run_ingest(d, desk)] == ["rejected:late_filing"]


# ------------------------------------------------------------------------------------------------ append-only
@pytest.mark.parametrize("table", HUB_TABLES + ("meta",))
def test_no_update_delete_or_truncate_on_any_hub_table(hub, table):
    d, desk = hub
    configure(d)
    H.write(desk, H.make())
    run_ingest(d, desk)
    H.write(desk, H.make(idea_id="x"), name="bad", bundle_sha256="0" * 64)
    run_ingest(d, desk)
    track(d, H.FakePrices(H.market()))
    with connect(d["TRACKER"]) as c:
        c.execute("INSERT INTO registrar.gate_snapshot (horizon, at, state, report) VALUES ('swing', now(), 'closed: unset', '{}')")
    assert q(d["OWNER"], f"SELECT count(*) FROM registrar.{table}")[0][0] >= 1
    for role in ("FILER", "TRACKER", "OWNER"):                                              # the privilege AND the trigger: even the owner cannot
        with connect(d[role]) as c:
            for sql in (f"UPDATE registrar.{table} SET ingest_time = now()", f"DELETE FROM registrar.{table}", f"TRUNCATE registrar.{table} CASCADE"):
                with pytest.raises((errors.InsufficientPrivilege, errors.RaiseException)):
                    c.execute(sql)


# ------------------------------------------------------------------------------------------------ visibility
def test_reader_sees_public_rows_only_and_nothing_about_a_submitter(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(idea_id="pub"), name="a")
    H.write(desk, H.make(idea_id="sub", origin="user", visibility="submitter", verdict="reject", symbol="ABC"), name="b")
    H.write(desk, H.make(idea_id="usr", origin="user", visibility="public"), name="c")
    assert sorted(x.result for x in run_ingest(d, desk)) == ["ingested"] * 3
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(3,)]
    assert q(d["RO"], "SELECT idea_id, origin FROM registrar.public_idea ORDER BY idea_id") == [("pub", "system"), ("usr", "user")]
    for v in ("public_draft", "public_verdict", "public_thesis_version", "public_thesis_event"):
        text = json.dumps([list(map(str, r)) for r in q(d["RO"], f"SELECT * FROM registrar.{v}")])
        assert "ABC" not in text and "sub" not in text.replace("submitter", ""), v
    assert q(d["RO"], "SELECT count(*) FROM registrar.public_thesis_event") == [(4,)]
    for t in HUB_TABLES:                                                       # a direct query of a base table is denied to the reader
        with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(f"SELECT * FROM registrar.{t}")
    cols = {r[0] for r in q(d["RO"], "SELECT column_name FROM information_schema.columns WHERE table_schema='registrar' AND table_name LIKE 'public_%%'")}
    assert not {"visibility", "bundle_sha256", "submitter", "token_name", "submission_id"} & cols
    assert {r[0] for r in q(d["RO"], "SELECT column_name FROM information_schema.columns WHERE table_name='stats_idea_grade'")} == {"origin", "visibility", "horizon", "excess_pct", "as_of"}
    with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute("INSERT INTO registrar.public_idea (idea_id) VALUES ('x')")


def test_no_submitter_token_or_submission_column_exists_anywhere(hub):
    d, _ = hub
    cols = {r[0] for r in q(d["OWNER"], "SELECT column_name FROM information_schema.columns WHERE table_schema='registrar'")}
    assert not {"submitter", "token_name", "token", "submission_id", "user_id"} & cols


# ------------------------------------------------------------------------------------------------ tracking and grades
def track(d, prices, at=H.NOW):
    with clock.frozen(at):
        return hub_track.run_track(d["TRACKER"], prices, now=at)


def filed(d, desk, **kw):
    configure(d)
    H.write(desk, H.make(**kw))
    assert run_ingest(d, desk)[0].result == "ingested"


def events(d):
    return q(d["OWNER"], "SELECT kind, detail->>'date', detail->>'price' FROM registrar.thesis_event WHERE kind NOT IN ('filed','published') ORDER BY event_id")


def test_tracking_fills_hits_target_writes_outcome_and_grades(hub):
    d, desk = hub
    filed(d, desk)
    res = track(d, H.FakePrices(H.market()))
    assert events(d) == [("entry_triggered", "2026-03-03", "100.000000"), ("tp_hit", "2026-03-04", "110.000000")]
    # filled at 100 (open 101 > entry), exit 110: +10 %, R = 10/5 = 2; benchmark open 03-03 200 -> close 03-04 210 = 5 %, excess 5
    row = q(d["OWNER"], "SELECT rule_version, status, realized_return_pct::text, r_multiple::text, excess_pct::text, \"window\"->>'dividends' FROM registrar.outcome")[0]
    assert row == ("hub-shadow-1", "closed", "10.000000", "2.000000", "5.000000", "ignored")
    # idea grades: 1, 2, 3, 5 and 10 sessions are reached by 03-20 (14 sessions from 03-03); 15 is not.
    # 5: XYZ open 03-03 101 -> close 03-09 111 = 9.900990; SPY open 200 -> close 200 = 0.
    g = {r[0]: r[1] for r in q(d["OWNER"], "SELECT horizon, excess_pct::text FROM registrar.idea_grade")}
    assert set(g) == {"1_sessions", "2_sessions", "3_sessions", "5_sessions", "10_sessions"} and g["5_sessions"] == "9.900990"
    assert res["events"] == 2 and res["outcomes"] == 1 and res["grades"] == 5 and res["errors"] == 0
    assert q(d["OWNER"], "SELECT status FROM registrar.job_runs WHERE job='hub_track'") == [("ok",)]
    # a second run changes nothing
    again = track(d, H.FakePrices(H.market()))
    assert (again["events"], again["outcomes"], again["grades"]) == (0, 0, 0)
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.thesis_event") == [(4,)]


def test_a_back_dated_thesis_cannot_fill_on_a_session_that_began_before_received_at(hub):
    """The plan would have filled and hit target on 03-03 and 03-04, but the thesis was received on the evening of 03-04."""
    d, desk = hub
    configure(d, lag=5)
    late = datetime(2026, 3, 4, 22, 0, tzinfo=timezone.utc)                      # after the 03-04 close
    H.write(desk, H.make())
    assert run_ingest(d, desk, at=late)[0].result == "ingested"
    flat_after = {date(2026, 3, i): ("111", "112", "110", "111") for i in (5, 6, 9, 10, 11)}     # never touches 100 again
    track(d, H.FakePrices(H.market(xyz=flat_after)))
    got = events(d)
    assert [e[0] for e in got] == ["expired_unfilled"] and got[0][1] == "2026-03-06"
    assert q(d["OWNER"], "SELECT status, realized_return_pct FROM registrar.outcome") == [("expired_unfilled", None)]


def test_incomplete_bars_keep_the_thesis_open_and_the_job_partial(hub):
    d, desk = hub
    filed(d, desk)
    m = H.market()
    del m["XYZ"][date(2026, 3, 4)]                                                # the symbol has no bar for a session of the calendar
    res = track(d, H.FakePrices(m))
    assert events(d) == [("entry_triggered", "2026-03-03", "100.000000")]            # nothing past the gap
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.outcome") == [(0,)]
    assert res["incomplete"] == 1
    st, detail = q(d["OWNER"], "SELECT status, detail FROM registrar.job_runs WHERE job='hub_track'")[0]
    assert st == "partial" and detail["complete"] is False
    track(d, H.FakePrices(H.market()))                                              # the bar arrives: the thesis closes
    assert [e[0] for e in events(d)] == ["entry_triggered", "tp_hit"]


def test_point_in_time_a_bar_revision_after_the_run_is_invisible(hub):
    d, desk = hub
    filed(d, desk)
    run_at = datetime(2026, 3, 4, 22, 0, tzinfo=timezone.utc)                       # after the 03-04 close
    stored = {date(2026, 3, 4): ("100", "104", "99", "103")}                          # as first stored: the target is not reached
    revision = {("XYZ", date(2026, 3, 4)): (datetime(2026, 3, 4, 23, 0, tzinfo=timezone.utc), ("100", "112", "99", "111"))}
    prices = H.FakePrices(H.market(xyz=stored), revisions=revision)
    track(d, prices, at=run_at)
    assert [e[0] for e in events(d)] == ["entry_triggered"]                            # the revision is stored after t: invisible at t
    track(d, prices, at=datetime(2026, 3, 4, 23, 30, tzinfo=timezone.utc))
    assert [e[0] for e in events(d)] == ["entry_triggered", "tp_hit"]                  # visible to a later run


def test_split_rescaling_is_applied_by_the_job(hub):
    d, desk = hub
    filed(d, desk)
    from labelling import Split
    xyz = {date(2026, 3, 4): ("50", "56", "49", "55")}
    track(d, H.FakePrices(H.market(xyz=xyz), splits={"XYZ": [Split(date(2026, 3, 4), 2)]}))
    # 2-for-1 on 03-04: the target 110 becomes 55 in raw terms; the raw high 56 reaches it, exit at 55 raw
    assert events(d)[-1] == ("tp_hit", "2026-03-04", "55.000000")
    assert q(d["OWNER"], "SELECT realized_return_pct::text FROM registrar.outcome") == [("10.000000",)]


def test_tracking_needs_the_calendar_symbol(hub):
    d, desk = hub
    hub_settings.set_value(d["OWNER"], "max_filing_lag_sessions", "2")
    with pytest.raises(hub_settings.SettingMissing, match="calendar_symbol"):
        track(d, H.FakePrices(H.market()))


def test_every_idea_is_graded_even_without_a_plan_or_with_a_rejection(hub):
    d, desk = hub
    configure(d)
    b = H.make(idea_id="disc", thesis=False, verdict=None)
    b["drafts"][0]["body"] = {"decision": "DISCARD", "reasons": ["no edge"]}
    H.write(desk, b, name="a")
    H.write(desk, H.make(idea_id="sub", origin="user", visibility="submitter", verdict="reject"), name="b")
    run_ingest(d, desk)
    track(d, H.FakePrices(H.market()))
    assert sorted(set(r[0] for r in q(d["OWNER"], "SELECT idea_id FROM registrar.idea_grade"))) == ["disc", "sub"]
    assert q(d["RO"], "SELECT count(*) FROM registrar.public_idea_grade") == [(5,)]       # the public idea, 1, 2, 3, 5 and 10 sessions
    assert q(d["RO"], "SELECT count(*) FROM registrar.stats_idea_grade WHERE visibility='submitter'")[0][0] == 5
    assert q(d["RO"], "SELECT count(*) FROM registrar.public_idea_grade WHERE idea_id='sub'") == [(0,)]


def test_cli_ingest_and_track_end_to_end(hub, monkeypatch, capsys):
    d, desk = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_FILER_DSN", d["FILER"])
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", d["TRACKER"])
    configure(d)
    H.write(desk, H.make())
    prices = H.FakePrices(H.market())
    with clock.frozen(H.RECEIVED):
        assert main(["--plane", "hub", "ingest", "--desk", str(desk)], source=prices) == 0
    assert "ingested" in capsys.readouterr().out
    with clock.frozen(H.NOW):
        assert main(["--plane", "hub", "track"], source=prices) == 0
        assert main(["--plane", "hub", "track", "--rerun"], source=prices) == 1          # --rerun is a v1.4 option: refused under the hub
    assert "tp_hit" in [e[0] for e in events(d)]
    capsys.readouterr()
    assert main(["--plane", "hub", "doctor"]) == 0
    assert "OK   plane: hub" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ review fixes
def test_a_poison_bundle_is_a_rejection_and_the_run_goes_on(hub):
    d, desk = hub
    configure(d)
    bad = H.make(idea_id="bad")
    bad["drafts"][0]["validator"]["profile_hash"] = "x\u0000y"            # NUL cannot be stored in jsonb: must not crash the run
    H.write(desk, bad, name="a")
    H.write(desk, H.make(idea_id="good"), name="b")
    assert sorted(x.result for x in run_ingest(d, desk)) == ["ingested", "rejected:schema"]
    assert q(d["OWNER"], "SELECT idea_id FROM registrar.idea") == [("good",)]
    assert run_ingest(d, desk) == []


def test_an_unreadable_calendar_refuses_instead_of_waving_everything_through(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(bars_as_of="2026-01-02T21:00:00Z"))           # months old: must never pass because the calendar came back empty
    with pytest.raises(RuntimeError, match="calendar"):
        run_ingest(d, desk, cal=lambda symbol, start, asof: H.HC.Calendar([]))
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)] and not (desk / "receipts").exists()


def test_the_owners_numbers_are_not_writable_by_any_job_role(hub):
    d, _ = hub
    for role in ("APP", "FILER", "TRACKER"):
        with connect(d[role]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.hub_settings (key, value) VALUES ('max_filing_lag_sessions', '9999')")
    for role in ("FILER", "TRACKER"):
        with connect(d[role]) as c:
            assert c.execute("SELECT count(*) FROM registrar.hub_settings").fetchone() == (0,)      # the jobs still read them


def test_reader_views_are_security_barriers(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(idea_id="sub", origin="user", visibility="submitter", verdict="reject", symbol="HIDDEN"), name="a")
    H.write(desk, H.make(idea_id="pub", symbol="SHOWN"), name="b")
    run_ingest(d, desk)
    for v in ("public_idea", "public_draft", "public_verdict", "public_thesis_version", "public_thesis_event", "public_outcome", "public_idea_grade"):
        opts = q(d["OWNER"], "SELECT reloptions FROM pg_class WHERE oid = %s::regclass", f"registrar.{v}")[0][0]
        assert opts and "security_barrier=true" in opts, v
    # a leaky predicate (a cast error quotes the value) must only ever see rows the view lets through
    with connect(d["RO"]) as c, pytest.raises(psycopg.errors.InvalidTextRepresentation) as e:
        c.execute("SELECT * FROM registrar.public_idea WHERE symbol::int > 0")
    assert "HIDDEN" not in str(e.value)


def test_a_bar_of_a_session_that_has_not_closed_is_not_used(hub):
    d, desk = hub
    filed(d, desk)
    mid = datetime(2026, 3, 4, 15, 0, tzinfo=timezone.utc)                        # 10:00 New York on 03-04, session open
    prices = H.FakePrices(H.market(), known={("XYZ", date(2026, 3, 4)): datetime(2026, 3, 4, 14, 45, tzinfo=timezone.utc),
                                             ("SPY", date(2026, 3, 4)): datetime(2026, 3, 4, 14, 45, tzinfo=timezone.utc)})
    track(d, prices, at=mid)                                                      # the feeder already holds a (partial) 03-04 bar
    assert [e[0] for e in events(d)] == ["entry_triggered"]                        # a half-day bar never closes a thesis for good
    track(d, prices, at=datetime(2026, 3, 4, 22, 0, tzinfo=timezone.utc))
    assert [e[0] for e in events(d)] == ["entry_triggered", "tp_hit"]


def test_read_only_commands_of_the_personal_plane_refuse_a_hub_database(hub, monkeypatch, capsys):
    d, _ = hub
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    for argv in (["report", "weekly"], ["track-record"]):
        assert main(argv) == 1
        assert "belongs to plane=hub" in capsys.readouterr().out
