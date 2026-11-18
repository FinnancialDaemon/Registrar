from datetime import date

import pytest

from predictor.store import HoldoutAlreadyOpened, MemoryStore

pytestmark = pytest.mark.unit


def test_open_requires_reason_logs_and_is_once_per_code_and_params_hash():
    s = MemoryStore()
    assert not s.holdout_opened("rule_v0", "0.1", "c1", "p1")
    with pytest.raises(ValueError):
        s.open_holdout("rule_v0", "0.1", "c1", "p1", "  ", "me")
    s.open_holdout("rule_v0", "0.1", "c1", "p1", "final check", "me")
    assert s.holdout_opened("rule_v0", "0.1", "c1", "p1")
    # same version string, different code or params: a new predictor, still sealed
    assert not s.holdout_opened("rule_v0", "0.1", "c2", "p1")
    assert not s.holdout_opened("rule_v0", "0.1", "c1", "p2")
    assert not s.holdout_opened("rule_v0", "0.2", "c1", "p1")
    with pytest.raises(HoldoutAlreadyOpened):
        s.open_holdout("rule_v0", "0.1", "c1", "p1", "again", "me")
    s.open_holdout("rule_v0", "0.1", "c2", "p1", "new code, new window", "me")   # allowed: its own window
    log = s.holdout_log()
    assert log[0]["reason"] == "final check" and log[0]["opened_by"] == "me"
    assert log[0]["code_hash"] == "c1" and log[0]["params_hash"] == "p1" and log[0]["ingest_time"]
    assert len(log) == 2


def test_holdout_window_immutable():
    s = MemoryStore()
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    with pytest.raises(ValueError):
        s.ensure_holdout(date(2025, 2, 1), date(2025, 12, 31))
