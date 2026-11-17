from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from predictor import pit
from predictor.holdout import HoldoutSealed, Seal
from predictor_fixtures import feed

pytestmark = pytest.mark.unit


def test_historic_filters_by_event_time_and_stamps_quality():
    f = feed(("AAA",))
    src = pit.Source(f)
    bars = src.bars("AAA", date(2019, 3, 1), "historic_approx")
    assert bars and bars[-1]["ts"] <= date(2019, 3, 1) and bars[-1]["ts"] == date(2019, 3, 1)
    assert {b["data_quality"] for b in bars} == {"event_time_cut"}
    assert isinstance(bars[0]["close"], Decimal)
    assert all(a == (s, None) for a, s in zip(f.calls, ["AAA"]))   # no asof for historic


def test_historic_fetches_once_per_symbol():
    f = feed(("AAA",))
    src = pit.Source(f)
    src.bars("AAA", date(2019, 3, 1), "historic_approx")
    src.bars("AAA", date(2019, 4, 1), "historic_approx")
    assert len(f.calls) == 1


def test_live_forward_passes_asof():
    f = feed(("AAA",))
    pit.Source(f).bars("AAA", datetime(2026, 1, 5, 21, 0, tzinfo=timezone.utc), "live_forward")
    assert f.calls == [("AAA", "2026-01-05T21:00:00Z")]


def test_unknown_mode_refused():
    with pytest.raises(pit.PitError):
        pit.Source(feed(("AAA",))).bars("AAA", date(2019, 1, 1), "whatever")


def test_sealed_window_refuses_and_never_returns_sealed_bars():
    seal = Seal(date(2025, 1, 1), date(2025, 12, 31), opened=False)
    src = pit.Source(feed(("AAA",)), seal=seal)
    assert src.bars("AAA", date(2024, 12, 31), "historic_approx")[-1]["ts"] <= date(2024, 12, 31)
    with pytest.raises(HoldoutSealed):
        src.bars("AAA", date(2025, 1, 2), "historic_approx")
    assert max(b["ts"] for b in src.series("AAA", date(2024, 12, 31))) <= date(2024, 12, 31)


def test_opened_seal_allows():
    seal = Seal(date(2025, 1, 1), date(2025, 12, 31), opened=True)
    src = pit.Source(feed(("AAA",)), seal=seal)
    assert src.bars("AAA", date(2025, 6, 2), "historic_approx")[-1]["ts"] <= date(2025, 6, 2)


def test_http_fetcher_never_leaks_token(monkeypatch, tmp_path):
    tok = tmp_path / "t"
    tok.write_text("df_abc_SECRETVALUE\n")
    f = pit.http_fetcher("http://127.0.0.1:1/v1", tok)   # nothing listens: connection refused
    with pytest.raises(pit.PitError) as e:
        f("AAA")
    assert "SECRETVALUE" not in str(e.value)
