"""The Hub's go-live gate (D35, registrar-hub.md section 7): `registrar --plane hub gate-snapshot`, and after every `track`.

Per horizon class (only `SWING` exists in the code), from the CLOSED, FILLED shadow outcomes of PUBLISHED theses (outcome.status = 'closed'
and a `published` event): the gate is `open` only when every criterion the owner set passes: minimum closed filled theses, minimum calendar
span (first entry to last exit), minimum mean excess return versus the benchmark, and the lower bound of the confidence interval of the
mean excess above zero. The interval is a percentile bootstrap over ENTRY-WEEK clusters (ISO week of the fill date: theses entered in the
same week resample together, because they share a market regime); the unclustered interval is reported next to it for comparison. The
bootstrap is seeded (`random.Random(seed)`), so the same rows and settings give the same report; seed, resamples and confidence level are
in the report.

No default anywhere: gate_min_closed_filled, gate_min_span_days, gate_min_mean_excess_pct, confidence_level, bootstrap_seed and
bootstrap_resamples are the owner's (`settings set`). Any one unset => state `closed: unset` and `missing` names every unset one. The gate
blocks nothing. Money and returns are Decimal end to end (strings in the report); no float. Rows are never updated: a gate_snapshot row is
appended per run. The v1.4 `gate` table (personal plane) is not touched."""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal

import psycopg
from psycopg.types.json import Jsonb

from . import clock, plane
from . import hub_settings as SET

HORIZON_CLASS = "SWING"
Q6 = Decimal("0.000001")


@dataclass(frozen=True)
class Obs:
    thesis_id: str
    entry_date: date
    exit_date: date
    excess_pct: Decimal


def q6(x: Decimal | None) -> str | None:
    return None if x is None else str(x.quantize(Q6, rounding=ROUND_HALF_EVEN))


def week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def median(values: list[Decimal]) -> Decimal | None:
    v = sorted(values)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def bootstrap_interval(clusters: list[list[Decimal]], *, confidence: Decimal, seed: int, resamples: int) -> dict | None:
    """Percentile interval of the mean over observations, resampling whole clusters with replacement (a singleton cluster per
    observation is the unclustered bootstrap). None when there is nothing to resample."""
    if not clusters:
        return None
    sums = [(sum(c, Decimal(0)), len(c)) for c in clusters]
    rng = random.Random(seed)
    k = len(sums)
    means = []
    for _ in range(resamples):
        s, n = Decimal(0), 0
        for _ in range(k):
            cs, cn = sums[rng.randrange(k)]
            s += cs
            n += cn
        means.append(s / n)
    means.sort()
    lo = int(((1 - confidence) / 2 * resamples).to_integral_value(ROUND_FLOOR))
    return {"lower": q6(means[lo]), "upper": q6(means[resamples - 1 - lo]), "confidence_level": format(confidence, "f"), "seed": seed,
            "resamples": resamples, "method": "percentile bootstrap"}


def evaluate(observations: list[Obs], settings: dict, *, excluded_no_benchmark: int = 0) -> dict:
    """The gate report from observations and the owner's settings (`{key: text or None}`). Pure."""
    n = len(observations)
    by_week: dict[str, list[Decimal]] = {}
    for o in sorted(observations, key=lambda o: (o.entry_date, o.thesis_id)):
        by_week.setdefault(week_key(o.entry_date), []).append(o.excess_pct)
    mean = (sum((o.excess_pct for o in observations), Decimal(0)) / n) if n else None
    span = (max(o.exit_date for o in observations) - min(o.entry_date for o in observations)).days if n else None
    report = {"horizon": HORIZON_CLASS, "rule": "hub-gate-1", "n": n, "clusters": len(by_week), "cluster_weeks": sorted(by_week),
              "mean_excess_pct": q6(mean), "span_days": span, "excluded_no_benchmark": excluded_no_benchmark,
              "clustering": "ISO week of the entry (fill) date", "interval": None, "unclustered_interval": None}
    missing = [k for k in SET.GATE_KEYS if settings.get(k) is None]
    if missing:
        return {**report, "state": "closed: unset", "missing": missing, "criteria": {}}
    conf, seed, res = Decimal(settings["confidence_level"]), int(settings["bootstrap_seed"]), int(settings["bootstrap_resamples"])
    interval = bootstrap_interval(list(by_week.values()), confidence=conf, seed=seed, resamples=res)
    unclustered = bootstrap_interval([[o.excess_pct] for o in observations], confidence=conf, seed=seed, resamples=res)
    need_n, need_span, need_mean = int(settings["gate_min_closed_filled"]), int(settings["gate_min_span_days"]), Decimal(settings["gate_min_mean_excess_pct"])
    criteria = {
        "min_closed_filled": {"required": need_n, "actual": n, "pass": n >= need_n},
        "min_span_days": {"required": need_span, "actual": span, "pass": span is not None and span >= need_span},
        "min_mean_excess_pct": {"required": format(need_mean, "f"), "actual": q6(mean), "pass": mean is not None and mean >= need_mean},
        "lower_bound_above_zero": {"required": "> 0", "actual": interval["lower"] if interval else None,
                                   "pass": interval is not None and Decimal(interval["lower"]) > 0},
    }
    ok = all(c["pass"] for c in criteria.values())
    return {**report, "state": "open" if ok else "closed: criteria", "missing": [], "criteria": criteria,
            "interval": interval, "unclustered_interval": unclustered}


SQL_OBS = (
    "SELECT o.thesis_id, (e.detail->>'date')::date, o.as_of, o.excess_pct FROM registrar.outcome o "
    "JOIN registrar.thesis_event p ON p.thesis_id = o.thesis_id AND p.kind = 'published' "
    "JOIN registrar.thesis_event e ON e.thesis_id = o.thesis_id AND e.kind = 'entry_triggered' "
    "WHERE o.status = 'closed' ORDER BY o.thesis_id")


def observations(conn) -> tuple[list[Obs], int]:
    out, skipped = [], 0
    for tid, entry, exit_, ex in conn.execute(SQL_OBS):
        if ex is None:
            skipped += 1
        else:
            out.append(Obs(tid, entry, exit_, Decimal(ex)))
    return out, skipped


def snapshot(dsn: str, *, now: datetime | None = None) -> dict:
    """Compute the report from the record and append one gate_snapshot row. Never refuses for unset numbers: `closed: unset` IS the answer."""
    now = now or clock.now()
    with psycopg.connect(dsn, autocommit=True) as conn:
        plane.verify(conn, "hub")
        settings = {k: SET.get(conn, k) for k in SET.GATE_KEYS}
        obs, skipped = observations(conn)
        report = evaluate(obs, settings, excluded_no_benchmark=skipped)
        conn.execute("INSERT INTO registrar.gate_snapshot (horizon, at, state, report) VALUES (%s,%s,%s,%s)",
                     (HORIZON_CLASS, now, report["state"], Jsonb(report)))
    return report
