"""Deterministic synthetic bars and shared inputs for the predictor tests. All values are test inputs:
example, not a recommendation."""
import hashlib
from datetime import date, timedelta
from decimal import Decimal

from labelling import Rule

EX_PARAMS = {  # rule_v0 example values
    "n_down": 3, "liquidity_lookback": 20, "min_avg_dollar_volume": 1_000_000,
    "entry_limit_pct": 1.0, "target_pct": 3.0, "stop_pct": 3.0, "max_holding_days": 10,
    "entry_window_sessions": 1, "success_threshold_pct": 0.0, "success_window_sessions": 5,
}
NULL_PARAMS = {k: v for k, v in EX_PARAMS.items() if k not in ("n_down", "liquidity_lookback", "min_avg_dollar_volume")}
NULL_PARAMS.update({"seed": 7, "p": 0.1})
RULE = Rule("rv-ex-1", Decimal(5), Decimal(0), Decimal(1000), (1, 5, 20), "as_traded")


def _r(seed, i):
    return int(hashlib.sha256(f"{seed}|{i}".encode()).hexdigest()[:8], 16) / 2**32 - 0.5


def series(seed, start=date(2018, 1, 2), end=date(2025, 12, 31), vol=5_000_000):
    """DataFeeder-shaped rows (ts text, float prices), Mon-Fri."""
    rows, d, px, i = [], start, 100.0, 0
    while d <= end:
        if d.weekday() < 5:
            o = px * (1 + _r(seed, i) * 0.01)
            c = o * (1 + _r(seed, i + 10**6) * 0.04)
            h, lo = max(o, c) * 1.01, min(o, c) * 0.99
            rows.append({"ts": d.isoformat(), "open": round(o, 4), "high": round(h, 4), "low": round(lo, 4),
                         "close": round(c, 4), "volume": float(vol)})
            px, i = c, i + 1
        d += timedelta(days=1)
    return rows


class FakeFeed:
    """Stands in for the DataFeeder fetcher; records every call as (symbol, asof)."""
    def __init__(self, data):
        self.data, self.calls = data, []

    def __call__(self, symbol, asof=None):
        self.calls.append((symbol, asof))
        return [dict(r) for r in self.data.get(symbol, [])]


def feed(symbols=("AAA", "BBB", "CCC"), **kw):
    return FakeFeed({s: series(s, **kw) for s in symbols})
