"""Plan-shaped thesis builder shared by the predictors (same plan format as Analysts, one grader)."""
from decimal import Decimal

from labelling.model import q6

PLAN_KEYS = ("entry_limit_pct", "target_pct", "stop_pct", "max_holding_days", "entry_window_sessions",
             "success_threshold_pct", "success_window_sessions")


def need(params: dict, keys) -> None:
    missing = [k for k in keys if k not in params]
    if missing:
        raise ValueError(f"missing parameters: {missing}")


def thesis(bundle: dict, p: dict) -> dict:
    """Long thesis: limit buy at last close + entry_limit_pct, target/stop as percent from the entry fill, time barrier."""
    last = bundle["bars"][-1]["close"]
    level = last * (1 + Decimal(str(p["entry_limit_pct"])) / 100)
    return {
        "symbol": bundle["symbol"], "direction": "long", "as_of": bundle["as_of"].isoformat(), "ref_price": q6(last),
        "plan": {"entry": [{"type": "price_below", "level": q6(level)}],
                 "stop": {"type": "pct_move_down", "pct": str(Decimal(str(p["stop_pct"]))), "from": "entry"},
                 "target": {"type": "pct_move_up", "pct": str(Decimal(str(p["target_pct"]))), "from": "entry"},
                 "entry_window_sessions": int(p["entry_window_sessions"]), "max_holding_days": int(p["max_holding_days"])},
        "success": {"metric": p.get("success_metric", "return"), "threshold_pct": str(Decimal(str(p["success_threshold_pct"]))),
                    "window_sessions": int(p["success_window_sessions"])},
    }
