import json

import pytest

from predictor.cli import main
from predictor.store import MemoryStore
from predictor_fixtures import EX_PARAMS, NULL_PARAMS, feed

pytestmark = pytest.mark.unit


@pytest.fixture
def inputs(tmp_path):
    cfg = {"_note": "example, not a recommendation", "benchmark": "SPY",
           "rule": {"rule_version": "rv-ex-1", "slippage_bps": 5, "commission_per_order": 0, "notional": 1000,
                    "track_sessions": [1, 5, 20], "adjustment": "as_traded"},
           "params": {"rule_v0": EX_PARAMS, "null_random": NULL_PARAMS},
           "holdout": {"start": "2025-01-01", "end": "2025-12-31"},
           "walkforward": {"train_months": 12, "test_months": 6, "step_months": 6, "objective": "mean_trade_ret",
                           "min_sample": 1, "grid": {"rule_v0": [EX_PARAMS]}}}
    c = tmp_path / "c.json"; c.write_text(json.dumps(cfg))
    u = tmp_path / "u.txt"; u.write_text("AAA\nBBB\n")
    return c, u


def test_replay_prints_trial_count_and_writes_identical_output(inputs, tmp_path, capsys):
    c, u = inputs
    s, f = MemoryStore(), feed(("AAA", "BBB", "SPY"))
    base = ["replay", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u), "--from", "2019-01-02", "--to", "2019-12-31"]
    assert main(base + ["--out", str(tmp_path / "a.json")], store=s, fetch=f) == 0
    out = capsys.readouterr().out
    assert "trials logged" in out and "mode: historic_approx" in out
    assert main(base + ["--out", str(tmp_path / "b.json")], store=s, fetch=f) == 0
    assert (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes()
    assert "2" in capsys.readouterr().out.split("trials logged")[1][:20]


def test_replay_into_holdout_refused_until_opened(inputs, capsys):
    c, u = inputs
    s, f = MemoryStore(), feed(("AAA", "BBB", "SPY"))
    base = ["replay", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u), "--from", "2024-06-03", "--to", "2025-03-03"]
    assert main(base, store=s, fetch=f) == 1
    assert "sealed" in capsys.readouterr().out.lower()
    assert main(["holdout", "open", "--predictor", "rule_v0", "--reason", "x"], store=s, fetch=f) == 0
    assert main(base, store=s, fetch=f) == 0
    assert main(["holdout", "open", "--predictor", "rule_v0", "--reason", "again"], store=s, fetch=f) == 1


def test_open_needs_reason(capsys):
    assert main(["holdout", "open", "--predictor", "rule_v0"], store=MemoryStore()) == 2


def test_trials_and_walkforward(inputs, capsys):
    c, u = inputs
    s, f = MemoryStore(), feed(("AAA", "BBB", "SPY"))
    assert main(["walkforward", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u),
                 "--from", "2018-01-01", "--to", "2019-12-31"], store=s, fetch=f) == 0
    assert "trials logged" in capsys.readouterr().out
    assert main(["trials", "list"], store=s) == 0
    assert "total trials" in capsys.readouterr().out


def test_missing_benchmark_for_excess_return_fails(inputs, capsys):
    c, u = inputs
    cfg = json.loads(c.read_text()); cfg["params"]["rule_v0"]["success_metric"] = "excess_return"; del cfg["benchmark"]
    c.write_text(json.dumps(cfg))
    assert main(["replay", "--predictor", "rule_v0", "--config", str(c), "--universe", str(u), "--from", "2019-01-02",
                 "--to", "2019-03-01"], store=MemoryStore(), fetch=feed(("AAA", "BBB"))) == 1


def test_shipped_example_config_loads_and_names_spy(tmp_path):
    from pathlib import Path
    ex = Path(__file__).resolve().parents[2] / "examples"
    cfg = json.loads((ex / "predictor_inputs_example.json").read_text())
    assert cfg["benchmark"] == "SPY"
    from predictor.replay import load_universe
    syms = {s for s, _, _ in load_universe(ex / "universe_example.txt").entries}
    assert len(syms) == 30 and "SPY" not in syms
    s = MemoryStore()
    assert main(["replay", "--predictor", "rule_v0", "--config", str(ex / "predictor_inputs_example.json"), "--universe",
                 str(ex / "universe_example.txt"), "--from", "2019-01-02", "--to", "2019-03-29"], store=s,
                fetch=feed(tuple(syms) + ("SPY",), end=__import__("datetime").date(2019, 6, 1))) == 0
