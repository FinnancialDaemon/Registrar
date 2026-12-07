"""track_record on real Postgres as registrar_ro: the live cohort, the labelled replay cohort, the sealed holdout, and the
proof that no write route exists (INSERT/UPDATE/DELETE/DDL all fail for the role and for the tool's own session)."""
import json
import uuid
from datetime import date, datetime, timezone

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from conftest import connect
from registrar import clock, config, rules, track, track_record as T
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, FakePrices, add_rules, backdate_ingest, dumps, full, market, row, seal

pytestmark = pytest.mark.postgres


def _pred(sym, day, ret, label, pid="s5_pred", exit_day=None):
    d = exit_day or day
    return dict(predictor_id=pid, version="1", params_hash="a" * 64, code_hash="b" * 64, symbol=sym, event_time=day,
                replay_mode="historic_approx", data_quality="event_time_cut", thesis={"symbol": sym},
                outcome={"status": "closed", "label": label, "trade_ret_pct": ret, "rule_version": "rv", "bars_asof": d,
                         "entry": {"date": day, "session": 0}, "exit": {"date": d, "session": 1}})


@pytest.fixture(scope="module")
def seeded(pg, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    inst = "an-" + uuid.uuid4().hex
    add_rules(pg["APP"])      # S6: provenance rule stated explicitly (off)
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal(full()["pending"], inst)), home=home)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)     # the server stamps ingest_time; the fixtures are dated in the past
    v = rules.add(pg["APP"], {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5],
                              "adjustment": "as_traded", "min_sample": 1, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}, note="test example")
    asof = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
    track.run_track(pg["APP"], FakePrices(market()), now=asof)
    track.run_label(pg["APP"], now=asof)
    with connect(pg["PREDICTOR"]) as c:
        # the sealed window is immutable and the session DB may already hold one: adopt it
        h = c.execute("SELECT start_date, end_date FROM predictor.splits WHERE set_name='holdout' AND kind='holdout' AND window_idx=0").fetchone()
        if h is None:
            c.execute("INSERT INTO predictor.splits (set_name, kind, window_idx, start_date, end_date) VALUES ('holdout','holdout',0,%s,%s)",
                      (date(2025, 1, 1), date(2025, 12, 31)))
            h = (date(2025, 1, 1), date(2025, 12, 31))
        y = h[0].year
        ins, out = f"{y}-06-03", f"{y}-01-03"
        pre = f"{y - 5}-12-30"
        rid = c.execute("INSERT INTO predictor.runs (kind, params) VALUES ('replay', %s) RETURNING id", (Jsonb({}),)).fetchone()[0]
        for p in [_pred("AAA", "2016-03-01", "2.000000", "hit"), _pred("BBB", "2016-03-04", "-1.000000", "miss"),
                  _pred("HHH", ins, "99.000000", "hit"),
                  _pred("EEE", pre, "77.000000", "hit", exit_day=out),
                  _pred("AAA", "2016-03-01", "0.000000", "miss", pid="null_random"),
                  _pred("BBB", "2016-03-04", "-1.000000", "miss", pid="null_random")]:
            c.execute("INSERT INTO predictor.predictions (run_id, predictor_id, version, params_hash, code_hash, symbol, event_time, replay_mode,"
                      " data_quality, thesis, outcome, rule_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                      (rid, p["predictor_id"], p["version"], p["params_hash"], p["code_hash"], p["symbol"], p["event_time"], p["replay_mode"],
                       p["data_quality"], Jsonb(p["thesis"]), Jsonb(p["outcome"]), p["outcome"].get("rule_version")))
        # holdout opened by the predictor owner for rule_v0: the track record must STILL not show it
        c.execute("INSERT INTO predictor.holdout_log (predictor_id, version, code_hash, params_hash, reason, opened_by) VALUES (%s,%s,%s,%s,%s,%s)",
                  ("s5_pred", "1", "c" * 64, "p" * 64, "test: owner peeks", "tester"))
    return {"inst": inst, "v": v, "year": str(y)}


def test_live_cohort_counts_each_lineage_once(pg, seeded):
    rec = T.track_record(pg["RO"], instance_id=seeded["inst"], replay_mode="live_forward")
    assert rec["notice"] == "labelled input, not an instruction" and rec["min_sample"] == 1
    cs = rec["cohorts"]
    assert cs and all(c["replay_mode"] == "live_forward" and c["notice"] == T.NOTICE for c in cs)
    with connect(pg["RO"]) as c:
        counted = c.execute("SELECT count(*) FROM registrar.counted_outcomes c JOIN registrar.lineages l ON l.id=c.lineage_id "
                            "WHERE l.instance_id=%s", (seeded["inst"],)).fetchone()[0]
    assert sum(c["n_lineages"] for c in cs) == counted > 0
    assert {c["rule_version"] for c in cs} == {seeded["v"]}


def test_historic_cohort_labelled_separate_and_holdout_invisible_even_when_opened(pg, seeded):
    rec = T.track_record(pg["RO"], replay_mode="historic_approx", predictor_id="s5_pred")
    assert len(rec["cohorts"]) == 1
    c = rec["cohorts"][0]
    assert c["replay_mode"] == "historic_approx" and "never merged" in c["label"]
    assert c["n_lineages"] == 2 and (c["hit"], c["miss"]) == (1, 1)
    assert c["excess_vs_base_rate"]["excess_pct"] == "1.000000"
    blob = json.dumps(rec)
    assert "HHH" not in blob and "EEE" not in blob and seeded["year"] not in blob and "99.0" not in blob and "77.0" not in blob


def test_default_call_has_both_modes_unmerged(pg, seeded):
    modes = [c["replay_mode"] for c in T.track_record(pg["RO"])["cohorts"]]
    assert "live_forward" in modes and "historic_approx" in modes


def test_min_sample_comes_from_rules_and_cannot_be_lowered(pg, seeded):
    with pytest.raises(T.TrackRecordError, match="below the rules"):
        T.track_record(pg["RO"], min_sample=0)
    rec = T.track_record(pg["RO"], replay_mode="historic_approx", predictor_id="s5_pred", min_sample=3)
    assert rec["cohorts"][0]["suppressed"] and "hit_rate" not in rec["cohorts"][0]


def test_refuses_without_min_sample_in_rules(pg, seeded):
    with connect(pg["APP"]) as c:
        rid = c.execute("INSERT INTO registrar.rules (params) VALUES (%s::jsonb) RETURNING version",
                        (json.dumps({"slippage_bps": 5, "commission_per_order": 1, "notional": 1, "track_sessions": [1], "adjustment": "x"}),)).fetchone()[0]
    try:
        with pytest.raises(T.TrackRecordError, match="min_sample"):
            T.track_record(pg["RO"])
    finally:
        pass  # append-only: the newer row stays; later tests pass rule_version explicitly
    with pytest.raises(T.TrackRecordError):
        T.track_record(pg["RO"], rule_version=rid)
    assert T.track_record(pg["RO"], rule_version=seeded["v"])["min_sample"] == 1


@pytest.mark.parametrize("role", ["APP", "PREDICTOR", "OWNER"])
def test_only_the_ro_role_is_accepted(pg, role):
    with pytest.raises(T.TrackRecordError, match="registrar_ro only"):
        T.track_record(pg[role])


def test_ro_role_cannot_write_anywhere(pg, seeded):
    stmts = ["INSERT INTO registrar.rules (params) VALUES ('{}')", "UPDATE registrar.rules SET note = 'x'", "DELETE FROM registrar.rules",
             "INSERT INTO registrar.outcomes (version_id) VALUES (1)", "UPDATE registrar.tracking SET label = 'hit'",
             "DELETE FROM registrar.lineages", "INSERT INTO registrar.job_runs (job, started_at, finished_at, status) VALUES ('x', now(), now(), 'ok')",
             "INSERT INTO predictor.runs (kind) VALUES ('replay')", "UPDATE predictor.predictions SET symbol = 'X'",
             "DELETE FROM predictor.splits", "UPDATE predictor.splits SET start_date = '2000-01-01'",
             "INSERT INTO predictor.holdout_log (predictor_id, version, reason, opened_by) VALUES ('p','1','r','u')",
             "TRUNCATE registrar.filings", "CREATE TABLE registrar.x (a int)", "CREATE TABLE public.x (a int)"]
    with connect(pg["RO"]) as c:
        assert c.execute("SELECT current_user").fetchone()[0] == "registrar_ro"
        for s in stmts:
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(s)


def test_tool_session_is_read_only_at_transaction_level(pg, seeded):
    conn = T._connect(pg["RO"])
    try:
        assert conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        with pytest.raises(psycopg.Error):
            conn.execute("SELECT 1; CREATE TEMP TABLE t (a int)")
    finally:
        conn.close()


def test_cli_json_out_uses_ro_dsn_only(pg, seeded, monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])           # present, must be ignored
    assert main(["track-record", "--replay-mode", "historic_approx"]) == 1     # no RO dsn: refused, app dsn not used
    assert "REGISTRAR_RO_DSN" in capsys.readouterr().out
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["RO"])
    assert main(["track-record", "--replay-mode", "live_forward", "--instance", seeded["inst"], "--rule-version", str(seeded["v"])]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["notice"] == "labelled input, not an instruction" and out["cohorts"]
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["APP"])
    assert main(["track-record"]) == 1
    assert "registrar_ro only" in capsys.readouterr().out
    assert main(["track-record", "--origin", "robot"]) == 2


def test_by_analyst_version_splits_cohorts_and_old_versions_are_unknown(pg, seeded):
    """R-99: the seeded bundle predates the stamp, so every counted version is `unknown`; the split keeps n and never invents an identity."""
    plain = T.track_record(pg["RO"], instance_id=seeded["inst"], replay_mode="live_forward", rule_version=seeded["v"])["cohorts"]
    by = T.track_record(pg["RO"], instance_id=seeded["inst"], replay_mode="live_forward", rule_version=seeded["v"], by_analyst_version=True)["cohorts"]
    assert all("analyst_identity" not in c for c in plain)
    assert by and all(c["analyst_identity"]["status"] == "unknown" and c["analyst_identity"]["model"] is None for c in by)
    assert sum(c["n_lineages"] for c in by) == sum(c["n_lineages"] for c in plain)
