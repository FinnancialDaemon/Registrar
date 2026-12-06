"""`GET /v1/stats` arithmetic (registrar-hub.md section 7): counts, mean and median excess, R-multiple and barrier distribution per source
(`origin`) and horizon, ALWAYS with the sample size and (when the owner set the numbers) a clustered bootstrap interval. A cell with fewer
rows than `min_sample_size` (the owner's number, no default) is suppressed: every rate is None, `suppressed` is true, only `n` shows.
`min_sample_size` unset raises SettingMissing (nothing is shown rather than a made-up threshold). Interval numbers unset: the interval is
None and `interval_unset` names them. No win rate without the benchmark: a row without an excess return is counted in `no_benchmark` and
in no rate. Submitter-only rows contribute counts and numbers, never a ticker, id or any text. Decimal only."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from . import hub_gate as G
from . import hub_settings as SET

INTERVAL_KEYS = ("confidence_level", "bootstrap_seed", "bootstrap_resamples")


@dataclass(frozen=True)
class GradeRow:
    origin: str
    visibility: str
    horizon: str
    excess_pct: Decimal
    as_of: date


@dataclass(frozen=True)
class OutcomeRow:
    origin: str
    excess_pct: Decimal | None
    r_multiple: Decimal | None
    barrier: str            # tp_hit | sl_hit | time_stop
    entry_date: date


def _rates(excess: list[tuple[Decimal, date]], cfg: dict) -> dict:
    vals = [e for e, _ in excess]
    weeks: dict[str, list[Decimal]] = {}
    for e, d in excess:
        weeks.setdefault(G.week_key(d), []).append(e)
    out = {"clusters": len(weeks), "mean_excess_pct": G.q6(sum(vals, Decimal(0)) / len(vals)) if vals else None,
           "median_excess_pct": G.q6(G.median(vals)), "win_rate_vs_benchmark": G.q6(Decimal(sum(1 for v in vals if v > 0)) / len(vals)) if vals else None,
           "interval": None, "interval_unset": []}
    unset = [k for k in INTERVAL_KEYS if cfg.get(k) is None]
    if unset:
        out["interval_unset"] = unset
    elif vals:
        out["interval"] = G.bootstrap_interval(list(weeks.values()), confidence=Decimal(cfg["confidence_level"]), seed=int(cfg["bootstrap_seed"]),
                                                resamples=int(cfg["bootstrap_resamples"]))
    return out


def _suppressed(base: dict) -> dict:
    return {**base, "suppressed": True, "clusters": None, "mean_excess_pct": None, "median_excess_pct": None, "win_rate_vs_benchmark": None,
            "interval": None, "interval_unset": []}


def compute(grade_rows: list[GradeRow], outcome_rows: list[OutcomeRow], cfg: dict) -> dict:
    if cfg.get("min_sample_size") is None:
        raise SET.SettingMissing("min_sample_size", "no statistic may be shown without the owner's minimum sample size")
    floor = int(cfg["min_sample_size"])
    cells = []
    for key in sorted({(r.origin, r.horizon) for r in grade_rows}):
        rows = [r for r in grade_rows if (r.origin, r.horizon) == key]
        base = {"source": key[0], "horizon": key[1], "n": len(rows), "submitter_rows": sum(1 for r in rows if r.visibility == "submitter")}
        cells.append(_suppressed(base) if len(rows) < floor else {**base, "suppressed": False, **_rates([(r.excess_pct, r.as_of) for r in rows], cfg)})
    outs = []
    for origin in sorted({r.origin for r in outcome_rows}):
        rows = [r for r in outcome_rows if r.origin == origin]
        base = {"source": origin, "horizon": G.HORIZON_CLASS, "n": len(rows), "no_benchmark": sum(1 for r in rows if r.excess_pct is None)}
        if len(rows) < floor:
            outs.append({**_suppressed(base), "mean_r_multiple": None, "median_r_multiple": None, "barriers": None})
            continue
        rs = [r.r_multiple for r in rows if r.r_multiple is not None]
        barriers: dict[str, int] = {}
        for r in rows:
            barriers[r.barrier] = barriers.get(r.barrier, 0) + 1
        outs.append({**base, "suppressed": False, **_rates([(r.excess_pct, r.entry_date) for r in rows if r.excess_pct is not None], cfg),
                     "mean_r_multiple": G.q6(sum(rs, Decimal(0)) / len(rs)) if rs else None, "median_r_multiple": G.q6(G.median(rs)),
                     "barriers": dict(sorted(barriers.items()))})
    return {"min_sample_size": floor, "grades": cells, "outcomes": outs}
