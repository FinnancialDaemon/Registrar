"""Regression tests for defects found in review of src/predictor."""
from datetime import date, datetime, timezone

import pytest

from predictor import pit, report as R
from predictor.holdout import HoldoutSealed, Seal
from predictor.registry import get
from predictor.replay import Universe, replay
from predictor.store import MemoryStore
from predictor.walkforward import make_windows
from predictor_fixtures import EX_PARAMS, RULE, feed
from test_report import NULL, RULE as RROWS, build, cohort

pytestmark = pytest.mark.unit


def test_make_windows_zero_step_refused_not_infinite_loop():
    for args in ((12, 6, 0), (0, 6, 6), (12, 0, 6)):
        with pytest.raises(ValueError):
            make_windows(date(2018, 1, 1), date(2020, 12, 31), *args)


def test_make_windows_overlapping_test_windows_refused():
    # step < test length would count the same out-of-sample days twice in the score of record
    with pytest.raises(ValueError):
        make_windows(date(2018, 1, 1), date(2020, 12, 31), 12, 6, 3)


def test_universe_same_symbol_two_intervals_with_open_end():
    uni = Universe((("AAA", None, date(2019, 6, 30)), ("AAA", date(2019, 7, 1), None)))
    r = replay(get("rule_v0"), EX_PARAMS, uni, date(2019, 1, 2), date(2019, 12, 31), rule=RULE,
               source=pit.Source(feed(("AAA",))), store=MemoryStore())
    assert r.predictions


def test_live_forward_checks_the_seal():
    seal = Seal(date(2024, 1, 1), date(2024, 12, 31), opened=False)
    src = pit.Source(feed(("AAA",)), seal=seal)
    with pytest.raises(HoldoutSealed):
        src.bars("AAA", datetime(2024, 6, 3, 21, tzinfo=timezone.utc), pit.LIVE)


def test_fetcher_non_object_answer_is_pit_error(monkeypatch, tmp_path):
    import io
    tok = tmp_path / "t"
    tok.write_text("tok\n")

    class R_:
        def read(self): return b"[1,2]"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class O:
        def open(self, req, timeout=0): return R_()

    monkeypatch.setattr(pit.urllib.request, "build_opener", lambda *a: O())
    with pytest.raises(pit.PitError):
        pit.http_fetcher("http://127.0.0.1:1/v1", tok)("AAA")


def test_fetcher_symbol_is_url_encoded(monkeypatch, tmp_path):
    tok = tmp_path / "t"
    tok.write_text("tok\n")
    seen = []

    class R_:
        def read(self): return b'{"bars": []}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class O:
        def open(self, req, timeout=0):
            seen.append(req.full_url)
            return R_()

    monkeypatch.setattr(pit.urllib.request, "build_opener", lambda *a: O())
    pit.http_fetcher("http://127.0.0.1:1/v1", tok)("AAA?asof=2000-01-01&x=/../y")
    assert "?asof=2000" not in seen[0] and "/../" not in seen[0] and seen[0].count("?") == 1


def test_suppressed_cohort_shows_no_hit_or_miss_counts():
    rep = build(RROWS + NULL, min_sample=5)
    c = cohort(rep, "rule_v0")
    assert c["suppressed"]
    assert "hit" not in c and "miss" not in c
    txt = R.render_text(rep).split("== rule_v0")[1].split("== null_random")[0]
    assert "hit 3" not in txt and "miss 1" not in txt


def test_visible_checks_tracking_dates():
    p = {"predictor_id": "x", "version": "1", "event_time": "2019-12-20",
         "outcome": {"bars_asof": None, "entry": None, "exit": None, "tracking": [{"session": 5, "date": "2020-01-10"}]}}
    assert not R.visible(p, {"start": "2020-01-01", "end": "2020-12-31"}, set())
