"""report on real Postgres as predictor_app: PgStore.report_predictions matches MemoryStore semantics."""
from datetime import date

import pytest

from predictor import report as R
from predictor.store import PgStore

pytestmark = pytest.mark.postgres


def _pred(sym, day, ret, label):
    return dict(predictor_id="rpt_pg", version="1", params_hash="a" * 64, code_hash="b" * 64, symbol=sym, event_time=day,
                replay_mode="historic_approx", data_quality="event_time_cut", thesis={"symbol": sym},
                outcome={"status": "closed", "label": label, "trade_ret_pct": ret, "rule_version": "rv",
                         "bars_asof": day, "entry": {"date": day, "session": 0}, "exit": {"date": day, "session": 1}})


def test_report_predictions_roundtrip_excludes_train_runs_and_feeds_the_report(pg):
    s = PgStore(pg["PREDICTOR"])
    s.save_run("walkforward_train", {}, [_pred("TRN", "2019-01-02", "50.000000", "hit")])
    s.save_run("replay", {}, [_pred("AAA", "2019-03-01", "2.000000", "hit"), _pred("BBB", "2019-03-04", "-1.000000", "miss")])
    s.save_run("replay", {}, [_pred("AAA", "2019-03-01", "2.000000", "hit")])   # rerun: same lineage
    rows = [r for r in s.report_predictions() if r["predictor_id"] == "rpt_pg"]
    assert {r["symbol"] for r in rows} == {"AAA", "BBB"} and all(r["source"] == "replay" for r in rows)
    assert isinstance(rows[0]["event_time"], str) and rows[0]["outcome"]["status"] == "closed"
    rep = R.build_report(rows, min_sample=2, trials=s.trials())
    c = next(x for x in rep["cohorts"] if x["predictor_id"] == "rpt_pg")
    assert (c["n_lineages"], c["hit"], c["miss"]) == (2, 1, 1) and c["expectancy_pct"] == "0.500000"
