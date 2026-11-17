from datetime import date

import pytest

from predictor.store import HoldoutAlreadyOpened, MemoryStore

pytestmark = pytest.mark.unit


def test_open_requires_reason_logs_and_is_once_per_version():
    s = MemoryStore()
    assert not s.holdout_opened("rule_v0", "0.1")
    with pytest.raises(ValueError):
        s.open_holdout("rule_v0", "0.1", "  ", "me")
    s.open_holdout("rule_v0", "0.1", "final check", "me")
    assert s.holdout_opened("rule_v0", "0.1") and not s.holdout_opened("rule_v0", "0.2")
    with pytest.raises(HoldoutAlreadyOpened):
        s.open_holdout("rule_v0", "0.1", "again", "me")
    log = s.holdout_log()
    assert log[0]["reason"] == "final check" and log[0]["opened_by"] == "me"


def test_holdout_window_immutable():
    s = MemoryStore()
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    s.ensure_holdout(date(2025, 1, 1), date(2025, 12, 31))
    with pytest.raises(ValueError):
        s.ensure_holdout(date(2025, 2, 1), date(2025, 12, 31))
