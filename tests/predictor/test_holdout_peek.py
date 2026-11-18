"""Review 2026-11-18: the sealed window has ONE set of dates, so every open is another look at it. The number of opens is shown
(status and report header, legacy unhashed rows included) and a second look needs an explicit flag."""
import json

import pytest

from predictor.cli import main
from predictor.store import HoldoutAlreadyOpened, MemoryStore
from predictor_fixtures import EX_PARAMS, NULL_PARAMS, feed

pytestmark = pytest.mark.unit
FLAG = "--i-know-this-is-another-peek"


@pytest.fixture
def inputs(tmp_path):
    cfg = {"benchmark": "SPY", "report": {"min_sample": 1},
           "rule": {"rule_version": "rv-ex-1", "slippage_bps": 5, "commission_per_order": 0, "notional": 1000,
                    "track_sessions": [1, 5, 20], "adjustment": "as_traded"},
           "params": {"rule_v0": EX_PARAMS, "null_random": NULL_PARAMS}, "holdout": {"start": "2025-01-01", "end": "2025-12-31"}}
    c = tmp_path / "c.json"; c.write_text(json.dumps(cfg))
    return c


def _open(c, s, *extra, pid="rule_v0"):
    return main(["holdout", "open", "--predictor", pid, "--config", str(c), "--reason", "r", *extra], store=s)


def test_store_counts_opens_including_legacy_unhashed_rows():
    s = MemoryStore()
    assert s.holdout_opens() == 0
    s._log.append({"id": 1, "predictor_id": "rule_v0", "version": "0.1", "code_hash": None, "params_hash": None, "reason": "old",
                   "opened_by": "me", "ingest_time": "t"})
    assert s.holdout_opens() == 1
    s.open_holdout("rule_v0", "0.1", "c", "p", "new", "me")
    assert s.holdout_opens() == 2


def test_first_open_needs_no_flag_a_second_one_does(inputs, capsys):
    s = MemoryStore()
    assert _open(inputs, s) == 0
    capsys.readouterr()
    assert _open(inputs, s, pid="null_random") == 1                      # another predictor = another peek at the same window
    assert FLAG in capsys.readouterr().out and s.holdout_opens() == 1
    assert _open(inputs, s, FLAG, pid="null_random") == 0 and s.holdout_opens() == 2


def test_any_prior_open_even_a_legacy_row_requires_the_flag(inputs, capsys):
    s = MemoryStore()
    s._log.append({"id": 1, "predictor_id": "x", "version": "0.1", "code_hash": None, "params_hash": None, "reason": "old",
                   "opened_by": "me", "ingest_time": "t"})
    assert _open(inputs, s) == 1 and FLAG in capsys.readouterr().out
    assert _open(inputs, s, FLAG) == 0


def test_status_shows_the_number_of_opens_and_legacy_rows(inputs, capsys):
    s = MemoryStore()
    s._log.append({"id": 1, "predictor_id": "x", "version": "0.1", "code_hash": None, "params_hash": None, "reason": "old",
                   "opened_by": "me", "ingest_time": "t"})
    assert _open(inputs, s, FLAG) == 0
    capsys.readouterr()
    assert main(["holdout", "status", "--predictor", "rule_v0", "--config", str(inputs)], store=s) == 0
    out = capsys.readouterr().out
    assert "opens of this window: 2" in out and "1 legacy" in out


def test_report_header_and_json_carry_the_opens(inputs, tmp_path, capsys):
    s, f = MemoryStore(), feed(("AAA", "SPY"))
    assert _open(inputs, s) == 0
    u = tmp_path / "u.txt"; u.write_text("AAA\n")
    assert main(["replay", "--predictor", "rule_v0", "--config", str(inputs), "--universe", str(u), "--from", "2019-01-02", "--to", "2019-12-31"],
                store=s, fetch=f) == 0
    capsys.readouterr()
    assert main(["report", "--config", str(inputs)], store=s, fetch=f) == 0
    assert "opens of the sealed window: 1" in capsys.readouterr().out
    assert main(["report", "--config", str(inputs), "--json"], store=s, fetch=f) == 0
    assert json.loads(capsys.readouterr().out)["holdout"]["opens"] == 1


def test_already_opened_message_does_not_promise_a_new_window():
    s = MemoryStore()
    s.open_holdout("p", "0.1", "c" * 10, "q" * 10, "r", "me")
    with pytest.raises(HoldoutAlreadyOpened) as e:
        s.open_holdout("p", "0.1", "c" * 10, "q" * 10, "r", "me")
    m = str(e.value)
    assert "new window" not in m and "same window" in m
