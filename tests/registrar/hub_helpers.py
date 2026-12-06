"""Builders for Desk bundles (desk-bundle/1) and a fake price source for the Registrar-Hub tests. No network, no database."""
import copy
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from labelling import bar, Split
from registrar import hub_bundle as HB
from registrar import hub_calendar as HC
from registrar.prices import Series

BARS_AS_OF = "2026-03-02T21:00:00Z"            # Monday 2026-03-02, after the close (EST)
RECEIVED = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)   # before the open of Tuesday 03-03: that is the first session that can fill
NOW = datetime(2026, 3, 20, 22, 0, tzinfo=timezone.utc)
WEEKDAYS = [date(2026, 3, 2) + timedelta(days=i) for i in range(30) if (date(2026, 3, 2) + timedelta(days=i)).weekday() < 5]

PLAN = {"ticker": "XYZ", "entry_price": "100", "entry_zone": {"low": "99", "high": "101"}, "entry_valid_until": "2026-03-06",
        "stop_price": "95", "target_price": "110", "time_stop_date": "2026-03-11", "rationale": "model text"}
DERIVED = {"expected_profit_pct": "10.000000", "max_risk_pct": "5.000000", "risk_reward": "2.000000", "horizon_sessions": 7,
           "reference_price": "99.50"}


def make(idea_id="idea-1", origin="system", visibility="public", verdict="approve", thesis=True, symbol="XYZ", bars_as_of=BARS_AS_OF, **over):
    plan = copy.deepcopy(PLAN)
    plan["ticker"] = symbol
    validator = {"valid": True, "rules": [{"rule": "V2", "passed": True, "detail": "99 < 100"}], "derived": copy.deepcopy(DERIVED),
                 "profile_hash": "p" * 8, "bars_as_of": bars_as_of}
    draft = {"draft_id": f"{idea_id}-d1", "n": 1,
             "body": {"decision": "PROPOSE", "reasons": ["why"], "plan": plan, "evidence": [{"ref": "https://server/v1/bars/XYZ", "note": "model note"}]},
             "validator": validator}
    b = {"schema": HB.FORMAT,
         "idea": {"idea_id": idea_id, "origin": origin, "symbol": symbol, "benchmark": "SPY", "plan_date": "2026-03-02",
                  "bars_as_of": bars_as_of, "visibility": visibility},
         "drafts": [draft],
         "verdicts": [{"verdict_id": f"{idea_id}-v1", "draft_id": f"{idea_id}-d1", "round": 1, "verdict": verdict, "concerns": [{"severity": "low", "text": "c"}]}] if verdict else [],
         "thesis": {"thesis_id": f"th-{idea_id}", "version": 1, "draft_id": f"{idea_id}-d1", "plan": copy.deepcopy(plan), "derived": copy.deepcopy(DERIVED),
                    "snapshot": {"reference_price": "99.50", "bars_as_of": bars_as_of},
                    "evidence": [{"ref": "https://server/v1/bars/XYZ", "note": "model note"}], "approved": verdict == "approve"} if thesis else None}
    for k, v in over.items():
        b[k] = v
    return b


def envelope(b, instance_id="desk", **over):
    n = 1 + len(b["drafts"]) + len(b["verdicts"]) + (1 if b["thesis"] else 0)
    env = {"instance_id": instance_id, "count": n, "bundle_sha256": HB.sha256_obj(b)}
    env.update(over)
    return {"envelope": env, "bundle": b}


def write(desk: Path, b, name="run1-1", **over) -> Path:
    """Write a bundle file the way the Desk would; returns the path."""
    (desk / "outbox").mkdir(parents=True, exist_ok=True)
    p = desk / "outbox" / f"{name}.bundle.json"
    p.write_text(json.dumps(envelope(b, **over), sort_keys=True))
    return p


def calendar(dates=WEEKDAYS):
    return lambda symbol, start, asof: HC.Calendar([d for d in dates if HC.session_close(d) <= asof])


class FakePrices:
    """series(symbol, start, asof) -> Series with only the bars known at asof (point in time). rows: symbol -> {date: (o,h,l,c)}."""

    def __init__(self, rows, known=None, splits=None, revisions=None):
        """revisions: {(symbol, date): (known_at, row)} replaces the stored row from `known_at` on (a bar revision)."""
        self.rows, self.known, self.splits, self.revisions = rows, known or {}, splits or {}, revisions or {}

    def series(self, symbol, start, asof):
        out = []
        for d, r in sorted(self.rows.get(symbol, {}).items()):
            k = self.known.get((symbol, d), HC.session_close(d))
            rev = self.revisions.get((symbol, d))
            if rev and rev[0] <= asof:
                r = rev[1]
            if d >= start and k <= asof:
                out.append(bar(d, *r))
        return Series(bars=out, splits=self.splits.get(symbol, []), bars_asof=f"{symbol}@{asof:%Y-%m-%d}")


def flat(price, dates=WEEKDAYS):
    p = Decimal(price)
    return {d: (str(p), str(p + 1), str(p - 1), str(p)) for d in dates}


def market(xyz=None, spy=None):
    """XYZ (the example thesis) and SPY (benchmark and calendar). Default: fills 03-03 at 100, target 110 on 03-04."""
    x = flat("111")
    x[date(2026, 3, 3)] = ("101", "102", "99", "100")
    x[date(2026, 3, 4)] = ("100", "112", "99", "111")
    s = flat("200")
    s[date(2026, 3, 4)] = ("200", "211", "199", "210")
    x.update(xyz or {})
    s.update(spy or {})
    return {"XYZ": x, "SPY": s}
