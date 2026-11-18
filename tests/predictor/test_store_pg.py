"""PredictorStore on real Postgres as predictor_app (skipped without the test DB; a skip does not verify)."""
from datetime import date

import psycopg
import pytest

from conftest import connect
from predictor.store import HoldoutAlreadyOpened, PgStore

pytestmark = pytest.mark.postgres


def test_trials_splits_predictions_roundtrip(pg):
    s = PgStore(pg["PREDICTOR"])
    n0 = s.trial_count()
    rec = dict(predictor_id="rule_v0", version="0.1", params_hash="a" * 64, code_hash="b" * 64, params={"x": 1},
               kind="replay", universe_hash="c" * 64, window_start=date(2019, 1, 1), window_end=date(2019, 12, 31),
               result={"n": 1})
    s.log_trial(rec)
    assert s.trial_count() == n0 + 1 and s.trials()[-1]["result"] == {"n": 1}
    pred = dict(predictor_id="rule_v0", version="0.1", params_hash="a" * 64, code_hash="b" * 64, symbol="AAA",
                event_time="2019-03-01", replay_mode="historic_approx", data_quality="event_time_cut",
                thesis={"a": 1}, outcome={"rule_version": "rv"})
    rid = s.save_run("replay", {"p": 1}, [pred])
    with connect(pg["RO"]) as c:
        assert c.execute("SELECT count(*) FROM predictor.predictions WHERE run_id=%s", (rid,)).fetchone()[0] == 1


def test_trial_log_cannot_be_edited_or_deleted_even_by_predictor_app(pg):
    s = PgStore(pg["PREDICTOR"])
    s.log_trial(dict(predictor_id="p", version="1", params_hash="a" * 64, code_hash="b" * 64, params={}, kind="replay",
                     universe_hash="c" * 64, window_start=date(2019, 1, 1), window_end=date(2019, 2, 1), result={}))
    with connect(pg["PREDICTOR"]) as c:
        with pytest.raises(psycopg.Error):
            c.execute("DELETE FROM predictor.trials")
        with pytest.raises(psycopg.Error):
            c.execute("UPDATE predictor.trials SET kind='replay'")


def test_replay_mode_only_historic_in_predictor_schema(pg):
    with connect(pg["PREDICTOR"]) as c:
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("INSERT INTO predictor.trials (predictor_id,version,params_hash,code_hash,params,kind,replay_mode,"
                      "universe_hash,window_start,window_end) VALUES ('p','1','a','b','{}','replay','live_forward','c',"
                      "'2019-01-01','2019-02-01')")


def test_holdout_once_per_code_params_hash_and_window_immutable(pg):
    s = PgStore(pg["PREDICTOR"])
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    with pytest.raises(ValueError):
        s.ensure_holdout(date(2025, 2, 1), date(2025, 12, 31))
    assert not s.holdout_opened("zz", "1", "c1", "p1")
    s.open_holdout("zz", "1", "c1", "p1", "why", "tester")
    assert s.holdout_opened("zz", "1", "c1", "p1")
    assert not s.holdout_opened("zz", "1", "c2", "p1") and not s.holdout_opened("zz", "1", "c1", "p2")
    with pytest.raises(HoldoutAlreadyOpened):
        s.open_holdout("zz", "1", "c1", "p1", "again", "tester")
    s.open_holdout("zz", "1", "c2", "p1", "new code", "tester")
    assert [r["code_hash"] for r in s.holdout_log()] == ["c1", "c2"]
    with connect(pg["PREDICTOR"]) as c:
        with pytest.raises(psycopg.Error):
            c.execute("DELETE FROM predictor.holdout_log")


def test_predictor_app_cannot_write_registrar_schema(pg):
    with connect(pg["PREDICTOR"]) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.job_runs (job,started_at,finished_at,status) VALUES ('x',now(),now(),'ok')")


def test_legacy_version_keyed_rows_do_not_open_anything(pg):
    s = PgStore(pg["PREDICTOR"])
    with connect(pg["PREDICTOR"]) as c:
        c.execute("INSERT INTO predictor.holdout_log (predictor_id, version, reason, opened_by) VALUES ('ll','1','old','me')")
    assert not s.holdout_opened("ll", "1", "c1", "p1")
    assert [r["code_hash"] for r in s.holdout_log() if r["predictor_id"] == "ll"] == [None]


def test_holdout_opens_counts_every_row_legacy_included(pg):
    s = PgStore(pg["PREDICTOR"])
    n = s.holdout_opens()
    s.open_holdout("cnt", "1", "c1", "p1", "why", "tester")
    with connect(pg["PREDICTOR"]) as c:
        c.execute("INSERT INTO predictor.holdout_log (predictor_id, version, reason, opened_by) VALUES ('cnt','0','old','me')")
    assert s.holdout_opens() == n + 2 == len(s.holdout_log())
