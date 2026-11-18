"""predictor report through the CLI on a MemoryStore with fixture bars (no DB, no network)."""
import json

import pytest

from predictor.cli import main
from predictor.store import MemoryStore
from predictor_fixtures import EX_PARAMS, NULL_PARAMS, feed

pytestmark = pytest.mark.unit


def _inputs(tmp_path, min_sample=1):
    cfg = {"benchmark": "SPY", "report": {"min_sample": min_sample},
           "rule": {"rule_version": "rv-ex-1", "slippage_bps": 5, "commission_per_order": 0, "notional": 1000,
                    "track_sessions": [1, 5, 20], "adjustment": "as_traded"},
           "params": {"rule_v0": EX_PARAMS, "null_random": {**NULL_PARAMS, "p": 0.3}},
           "holdout": {"start": "2025-01-01", "end": "2025-12-31"}}
    c = tmp_path / "r.json"
    c.write_text(json.dumps(cfg))
    u = tmp_path / "ru.txt"
    u.write_text("AAA\nBBB\nCCC\n")
    return c, u


def _replayed(tmp_path, min_sample=1):
    c, u = _inputs(tmp_path, min_sample)
    s, f = MemoryStore(), feed(("AAA", "BBB", "CCC", "SPY"))
    for pid in ("rule_v0", "null_random"):
        assert main(["replay", "--predictor", pid, "--config", str(c), "--universe", str(u), "--from", "2019-01-02",
                     "--to", "2019-12-31"], store=s, fetch=f) == 0
    return c, u, s, f


def _json(c, s, f, capsys, *extra):
    capsys.readouterr()
    assert main(["report", "--config", str(c), "--json", *extra], store=s, fetch=f) == 0
    return json.loads(capsys.readouterr().out)


def test_report_end_to_end_has_base_rate_trials_and_weaknesses(tmp_path, capsys):
    c, _, s, f = _replayed(tmp_path)
    capsys.readouterr()
    assert main(["report", "--config", str(c)], store=s, fetch=f) == 0
    out = capsys.readouterr().out
    assert "trials logged: 2 total" in out and "excess vs base rate" in out and "survivorship" in out
    assert "rule_v0" in out and "null_random" in out and "excess vs benchmark SPY" in out


def test_report_is_deterministic_and_reruns_do_not_inflate_n(tmp_path, capsys):
    c, u, s, f = _replayed(tmp_path)
    a = _json(c, s, f, capsys)
    assert a == _json(c, s, f, capsys)
    assert main(["replay", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u), "--from", "2019-01-02",
                 "--to", "2019-12-31"], store=s, fetch=f) == 0
    b = _json(c, s, f, capsys)
    assert [x["n_lineages"] for x in a["cohorts"]] == [x["n_lineages"] for x in b["cohorts"]]
    assert b["trials"]["total"] == a["trials"]["total"] + 1


def test_report_suppresses_below_min_sample(tmp_path, capsys):
    c, _, s, f = _replayed(tmp_path, min_sample=10_000)
    capsys.readouterr()
    assert main(["report", "--config", str(c)], store=s, fetch=f) == 0
    out = capsys.readouterr().out
    assert "suppressed" in out and "hit rate" not in out and "expectancy" not in out


def test_report_needs_min_sample_in_config(tmp_path, capsys):
    c, _, s, f = _replayed(tmp_path)
    cfg = json.loads(c.read_text())
    del cfg["report"]
    c.write_text(json.dumps(cfg))
    assert main(["report", "--config", str(c)], store=s, fetch=f) == 1
    assert "min_sample" in capsys.readouterr().out


def test_report_excludes_walkforward_train_runs(tmp_path, capsys):
    c, u = _inputs(tmp_path)
    cfg = json.loads(c.read_text())
    cfg["walkforward"] = {"train_months": 12, "test_months": 6, "step_months": 6, "objective": "mean_trade_ret",
                          "min_sample": 1, "grid": {"rule_v0": [EX_PARAMS]}}
    c.write_text(json.dumps(cfg))
    s, f = MemoryStore(), feed(("AAA", "BBB", "CCC", "SPY"))
    assert main(["walkforward", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u),
                 "--from", "2018-01-01", "--to", "2019-12-31"], store=s, fetch=f) == 0
    rep = _json(c, s, f, capsys)
    assert {x["source"] for x in rep["cohorts"]} == {"walkforward_oos"}
    assert "walkforward_train" in [k for k, _, _ in s._runs]
    assert rep["cohorts"][0]["n_lineages"] <= sum(len(ps) for k, _, ps in s._runs if k == "walkforward_test")


def test_report_never_reads_the_sealed_holdout_unless_opened(tmp_path, capsys):
    c, _, s, f = _replayed(tmp_path)
    sealed = {"predictor_id": "rule_v0", "version": "0.1", "params_hash": "x" * 64, "code_hash": "y", "symbol": "AAA",
              "event_time": "2025-03-03", "replay_mode": "historic_approx", "data_quality": "event_time_cut",
              "thesis": {}, "outcome": {"status": "closed", "label": "hit", "trade_ret_pct": "99.000000",
                                        "entry": {"date": "2025-03-04", "session": 0},
                                        "exit": {"date": "2025-03-05", "session": 1}, "bars_asof": "2025-03-31",
                                        "rule_version": "rv-ex-1"}}
    s.save_run("replay", {}, [sealed])
    capsys.readouterr()
    assert main(["report", "--config", str(c), "--json"], store=s, fetch=f) == 0
    out = capsys.readouterr().out
    assert "99.000000" not in out and "2025-03-0" not in out
    assert main(["holdout", "open", "--predictor", "rule_v0", "--config", str(c), "--reason", "x"], store=s, fetch=f) == 0
    capsys.readouterr()
    assert main(["report", "--config", str(c), "--json"], store=s, fetch=f) == 0
    assert "99.000000" not in capsys.readouterr().out      # the sealed row has other params/code hashes: still withheld
    s.open_holdout("rule_v0", "0.1", "y" , "x" * 64, "the row's own hashes", "me")
    assert main(["report", "--config", str(c), "--json"], store=s, fetch=f) == 0
    assert "99.000000" in capsys.readouterr().out


def test_report_queries_holdout_opened_once_per_distinct_hash_key(tmp_path, capsys):
    c, _, s, f = _replayed(tmp_path)
    calls = []
    real = s.holdout_opened

    def spy(*key):
        calls.append(key)
        return real(*key)

    s.holdout_opened = spy
    n_preds = len(s.report_predictions())
    capsys.readouterr()
    assert main(["report", "--config", str(c)], store=s, fetch=f) == 0
    assert n_preds > 2
    assert len(calls) == len(set(calls)) == 2
