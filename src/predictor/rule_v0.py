"""rule_v0: short-term mean reversion, price-only. Long after `n_down` consecutive down closes in a liquid name.
Every number is a PARAMETER (the user's politics); shipped example values are labelled "example, not a recommendation"."""
from decimal import Decimal

from . import plan

REQUIRED = ("n_down", "liquidity_lookback", "min_avg_dollar_volume") + plan.PLAN_KEYS


def predict(bundle: dict, params: dict) -> list[dict]:
    plan.need(params, REQUIRED)
    bars, n = bundle["bars"], int(params["n_down"])
    look = int(params["liquidity_lookback"])
    if len(bars) < max(n + 1, look):
        return []
    if not all(bars[-k]["close"] < bars[-k - 1]["close"] for k in range(1, n + 1)):
        return []
    recent = bars[-look:]
    if sum(b["close"] * Decimal(str(b["volume"])) for b in recent) / look < Decimal(str(params["min_avg_dollar_volume"])):
        return []
    return [plan.thesis(bundle, params)]
