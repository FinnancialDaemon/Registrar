"""Data types for the labelling library (stdlib only)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_EVEN

Q6 = Decimal("0.000001")


class LabellingError(ValueError):
    """Malformed input (plan, bars, rule). Never raised for a market situation such as no data."""


def D(x) -> Decimal:
    """Decimal from int, str or Decimal; floats go through str (the JSON number as written)."""
    if isinstance(x, Decimal):
        return x
    if isinstance(x, bool):
        raise LabellingError(f"not a number: {x!r}")
    try:
        v = Decimal(str(x))
    except Exception as exc:  # noqa: BLE001
        raise LabellingError(f"not a number: {x!r}") from exc
    if not v.is_finite():
        raise LabellingError(f"not a finite number: {x!r}")
    return v


def q6(x: Decimal | None) -> str | None:
    if x is None:
        return None
    v = x.quantize(Q6, rounding=ROUND_HALF_EVEN)
    if v == 0:
        v = abs(v)
    return format(v, "f")


@dataclass(frozen=True)
class Bar:
    date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def bar(d, o, h, low, c) -> Bar:
    """Build a validated Bar; `d` is a date or an ISO string."""
    dd = d if isinstance(d, date) else date.fromisoformat(d)
    b = Bar(dd, D(o), D(h), D(low), D(c))
    if min(b.open, b.high, b.low, b.close) <= 0 or b.high < max(b.open, b.close) or b.low > min(b.open, b.close):
        raise LabellingError(f"inconsistent bar {dd}: o={b.open} h={b.high} l={b.low} c={b.close}")
    return b


@dataclass(frozen=True)
class Split:
    """A corporate split. `ratio` = new shares per old share (2 = 2-for-1, 0.1 = 1-for-10 reverse).
    Bars on or after `ex_date` are as traded (post-split) and are converted to filing-time terms."""
    ex_date: date
    ratio: Decimal


@dataclass(frozen=True)
class Success:
    metric: str            # "return" or "excess_return"
    threshold_pct: Decimal
    window_sessions: int


@dataclass(frozen=True)
class Rule:
    """The user's labelling rules (politics). All required: nothing has a default here."""
    rule_version: str
    slippage_bps: Decimal            # applied against the direction on entry and exit fills
    commission_per_order: Decimal    # per order, two orders per round trip, in notional currency
    notional: Decimal                # simulated size per thesis
    track_sessions: tuple            # sessions after entry to snapshot, e.g. (1, 5, 20, 60) (example, not a recommendation)
    adjustment: str                  # corporate-action policy label, stamped on every outcome


@dataclass(frozen=True)
class Fill:
    date: date
    price: Decimal         # market price (filing-time terms), before slippage
    price_net: Decimal     # after slippage, against the direction
    reason: str            # entry: "level" | "open" | "next_open"; exit: stop|exit|target|time|delisted
    session: int           # index of the session in the bars supplied from first_session (0-based)

    def to_dict(self):
        return {"date": self.date.isoformat(), "price": q6(self.price), "price_net": q6(self.price_net),
                "reason": self.reason, "session": self.session}


@dataclass(frozen=True)
class Outcome:
    rule_version: str
    adjustment: str
    bars_asof: str | None
    direction: str
    status: str                      # closed | open | not_triggered | pending | no_data
    label: str                       # hit | miss | not_triggered | pending | no_data
    entry: Fill | None = None
    exit: Fill | None = None
    quantity: Decimal | None = None
    gross_ret_pct: Decimal | None = None
    trade_ret_pct: Decimal | None = None   # net of slippage and commission
    barrier: str | None = None             # stop | exit | target | time | delisted
    metric_value: Decimal | None = None
    mfe_pct: Decimal | None = None
    mfe_session: int | None = None
    mae_pct: Decimal | None = None
    mae_session: int | None = None
    tracking: tuple = ()
    notes: tuple = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {
            "rule_version": self.rule_version, "adjustment": self.adjustment, "bars_asof": self.bars_asof,
            "direction": self.direction, "status": self.status, "label": self.label,
            "entry": self.entry.to_dict() if self.entry else None,
            "exit": self.exit.to_dict() if self.exit else None,
            "quantity": q6(self.quantity), "gross_ret_pct": q6(self.gross_ret_pct),
            "trade_ret_pct": q6(self.trade_ret_pct), "barrier": self.barrier,
            "metric_value": q6(self.metric_value),
            "mfe_pct": q6(self.mfe_pct), "mfe_session": self.mfe_session,
            "mae_pct": q6(self.mae_pct), "mae_session": self.mae_session,
            "tracking": [dict(t) for t in self.tracking], "notes": list(self.notes),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
