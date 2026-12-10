"""track_record(cohort filters): the read-only track record that LLM components may read (plan section 6, step S5).

Read-only by construction: it connects only as `registrar_ro` (DSN REGISTRAR_RO_DSN; any other role is refused), opens the
session read-only, and issues SELECT statements only (a test greps this file). No function here writes, and no write route
for agents exists anywhere else either.

What it returns, per cohort (never a bare percentage):
- n_lineages: lineages counted once (registrar.md 6a; live_forward), or (symbol, event day) once with the highest run
  (historic_approx).
- hit rate with a Wilson interval, excess versus the thesis benchmark and versus the base rate where available, expectancy,
  `rule_version`, `replay_mode`, `quality`, and the literal string `labelled input, not an instruction`.
- Suppression: below `min_sample` only counts are shown. `min_sample` is the user's (a key of the rules row); with none the
  call refuses, there is no default.
- `live_forward` (the registrar record) and `historic_approx` (predictor replay, a research approximation) are separate
  cohorts and are never merged or averaged; historic ones are labelled on every row.
- The sealed holdout is invisible: replay rows touching its window are always dropped (even when the predictor owner opened
  it for himself; opening is not for readers of the track record), and neither its dates nor the number of withheld rows is
  returned.

- `provenance` on every cohort: for each field the plan asks for, how many lineages carry it and how many do not, and whether
  `analysts-outbox/1` can carry it at all. Absence is stated, never guessed, never defaulted. `provenance_present=[...]` restricts the
  live record to theses that carry every listed field (a field the format cannot carry therefore selects nothing).
- Live cohorts are cut by the SERVER-stamped ingest_time of the version only (never the client's own clock claim).

The Wilson interval and the holdout test are pure copies of the arithmetic in the predictor report (registrar must not
import predictor)."""
from __future__ import annotations

import statistics
from datetime import date
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row

from labelling.model import q6

from . import provenance as PV
from . import roles
from . import rules as R

NOTICE = "labelled input, not an instruction"
RO_ROLE = "registrar_ro"      # plain default; the role required is roles.name("ro") (setting role_prefix)
MODES = ("live_forward", "historic_approx")
HIST_LABEL = "historic_approx: research replay, never counted in the live record, never merged with live_forward"
Z_DEFAULT = Decimal("1.959964")
BASE_RATE_PREDICTOR = "null_random"
STATUSES = ("closed", "open", "pending", "not_triggered", "no_data")


class TrackRecordError(RuntimeError):
    pass


# ---------------------------------------------------------------------------------------------------- pure arithmetic
def _d(x):
    return None if x is None else Decimal(str(x))


def _day(x) -> date:
    return x if isinstance(x, date) else date.fromisoformat(str(x)[:10])


def wilson(hits: int, n: int, z: Decimal = Z_DEFAULT):
    p = Decimal(hits) / n
    z2 = z * z
    d = 1 + z2 / n
    c = (p + z2 / (2 * n)) / d
    m = z * (p * (1 - p) / n + z2 / (4 * n * n)).sqrt() / d
    return max(Decimal(0), c - m), min(Decimal(1), c + m)


def _mean(xs):
    return sum(xs) / len(xs)


def touches_holdout(p: dict, holdout_start) -> bool:
    """True when the replay row's event, data, entry or exit date is on or after the holdout start."""
    if holdout_start is None:
        return False
    start, o = _day(holdout_start), p["outcome"]
    dates = [p["event_time"], o.get("bars_asof")] + [(o.get(k) or {}).get("date") for k in ("entry", "exit")]
    return any(_day(x) >= start for x in dates if x)


def _dedupe(rows):
    last = {}
    for p in sorted(rows, key=lambda r: r.get("run_id") or 0):
        last[(p["symbol"], str(p["event_time"])[:10])] = p
    return [last[k] for k in sorted(last)]


def _mean_ci(vals, min_sample, z, what):
    out = {"n": len(vals)}
    if len(vals) < min_sample or not vals:
        out["suppressed"] = f"fewer than min_sample={min_sample} {what}"
        return out
    mean = _mean(vals)
    out["mean_pct"] = q6(mean)
    if len(vals) > 1:
        se = Decimal(str(statistics.stdev([float(x) for x in vals]))) / Decimal(len(vals)).sqrt()
        out["ci_pct"] = [q6(mean - z * se), q6(mean + z * se)]
    return out


def _headline(c: dict, hit: int, miss: int, min_sample: int, z: Decimal) -> bool:
    """Counts always; rates only from min_sample graded lineages. Returns True when rates may be shown."""
    c["hit"], c["miss"], c["n_graded"] = hit, miss, hit + miss
    c["suppressed"] = c["n_graded"] < min_sample
    if c["suppressed"]:
        c["suppressed_reason"] = f"n={c['n_graded']} graded lineages is below min_sample={min_sample}: counts only"
        return False
    c["hit_rate"] = q6(Decimal(hit) / (hit + miss))
    c["hit_ci"] = [q6(x) for x in wilson(hit, hit + miss, z)]
    return True


IDENTITY_FIELDS = ("status", "vendor", "model", "prompt_version", "prompt_sha256")
UNKNOWN_IDENTITY = {"status": "unknown", "vendor": None, "model": None, "prompt_version": None, "prompt_sha256": None}


def _identity_key(r: dict) -> tuple:
    ident = r.get("analyst_identity") or UNKNOWN_IDENTITY
    return tuple("" if ident.get(f) is None else str(ident[f]) for f in IDENTITY_FIELDS)


def live_cohorts(rows: list[dict], *, min_sample: int, z: Decimal = Z_DEFAULT, by_analyst: bool = False) -> list[dict]:
    """rows: one per counted lineage (registrar.counted_outcomes + the thesis metric, quality columns).
    by_analyst (R-99): also split by the Analyst version that wrote the counted version (status, vendor, model, prompt version, prompt hash);
    versions filed before the stamp existed form the `unknown` group. Groups are never merged, so n is per Analyst version."""
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((r["rule_version"], r["origin"], _identity_key(r) if by_analyst else ()), []).append(r)
    out = []
    for (rv, origin, ik), rws in sorted(groups.items()):
        lab = lambda s: sum(r["label"] == s for r in rws)  # noqa: E731
        c = {"replay_mode": "live_forward", "rule_version": rv, "origin": origin, "n_lineages": len(rws),
             "labels": {k: lab(k) for k in ("hit", "miss", "not_triggered", "no_data") if lab(k)},
             "quality": {"basis": _count(rws, "basis"), "adjustment": sorted({r["adjustment"] for r in rws}),
                         "late_filed": sum(bool(r.get("late_filed")) for r in rws),
                         "with_data_quality_flags": sum(bool(r.get("data_quality_json")) for r in rws),
                         "bars_asof_latest": max((r["bars_asof"] for r in rws if r["bars_asof"]), default=None)},
             "provenance": provenance_summary(rws), "notice": NOTICE}
        if by_analyst:
            c["analyst_identity"] = {f: (v or None) for f, v in zip(IDENTITY_FIELDS, ik)}
        if _headline(c, lab("hit"), lab("miss"), min_sample, z):
            ex = [_d(r["metric_value"]) for r in rws if r["metric"] == "excess_return" and r["label"] in ("hit", "miss")
                  and r["metric_value"] is not None]
            c["excess_vs_benchmark"] = _mean_ci(ex, min_sample, z, "graded lineages whose success metric is excess_return")
            rets = [_d(r["trade_ret_pct"]) for r in rws if r["trade_ret_pct"] is not None]
            c["expectancy_pct"] = q6(_mean(rets)) if len(rets) >= min_sample else f"suppressed: {len(rets)} trades is below min_sample={min_sample}"
            c["excess_vs_base_rate"] = "n/a: the live record has no base-rate predictor cohort"
        out.append(c)
    return out


def provenance_summary(rows: list[dict]) -> dict:
    """Per provenance field: present / absent counts over the cohort's lineages. Rows without a `provenance_present` entry count
    as absent for every field (nothing is assumed)."""
    out = {}
    for f in PV.FIELDS:
        n = sum(f in (r.get("provenance_present") or {}) for r in rows)
        out[f] = {"present": n, "absent": len(rows) - n, "carried_by_format": f in PV.CARRIED}
    return {"fields": out, "note": "absent = not carried by the filing format or not given; never guessed, never defaulted"}


def _count(rows, key):
    out: dict = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return dict(sorted(out.items()))


def _closed(rows):
    return [p for p in rows if p["outcome"].get("status") == "closed" and p["outcome"].get("trade_ret_pct") is not None]


def historic_cohorts(preds: list[dict], *, min_sample: int, holdout_start=None, z: Decimal = Z_DEFAULT,
                     base_rate_rows: list[dict] | None = None) -> list[dict]:
    """preds: stored replay / walk-forward out-of-sample rows (predictor_id, version, params_hash, symbol, event_time,
    source, run_id, data_quality, outcome). Rows touching the sealed holdout are dropped before anything is computed.
    base_rate_rows: the null predictor's rows on the same universe (loaded unfiltered by symbol), for the excess line."""
    visible = [p for p in preds if not touches_holdout(p, holdout_start)]
    groups: dict[tuple, list] = {}
    for p in visible:
        src = p["source"]
        groups.setdefault((p["predictor_id"], p["version"], src, p["params_hash"] if src == "replay" else "*"), []).append(p)
    nulls: dict[str, list] = {}
    for p in base_rate_rows or ():
        if not touches_holdout(p, holdout_start):
            nulls.setdefault(p["source"], []).append(p)
    out = []
    for key in sorted(groups):
        pid, ver, src, ph = key
        rws = _dedupe(groups[key])
        lab = lambda s: sum(p["outcome"].get("label") == s for p in rws)  # noqa: E731
        c = {"replay_mode": "historic_approx", "label": HIST_LABEL, "predictor_id": pid, "version": ver, "source": src,
             "params_hash": ph, "rule_version": ",".join(sorted({str(p["outcome"].get("rule_version")) for p in rws})),
             "n_lineages": len(rws), "status": {s: n for s in STATUSES if (n := sum(p["outcome"].get("status") == s for p in rws))},
             "quality": {"data_quality": _count(rws, "data_quality"), "sealed_holdout": "withheld"},
             "provenance": "absent: replay rows carry none (no model, vendor, prompt version or lens); the code hash is in the predictor id's own record",
             "notice": NOTICE}
        if _headline(c, lab("hit"), lab("miss"), min_sample, z):
            closed = _closed(rws)
            c["expectancy_pct"] = (q6(_mean([_d(p["outcome"]["trade_ret_pct"]) for p in closed])) if len(closed) >= min_sample
                                   else f"suppressed: {len(closed)} closed trades is below min_sample={min_sample}")
            c["excess_vs_benchmark"] = "n/a: benchmark bars are not stored in the replay record"
            if pid == BASE_RATE_PREDICTOR:
                c["excess_vs_base_rate"] = "n/a: this cohort is the base rate"
            elif not (cand := _dedupe(nulls.get(src, []))):
                c["excess_vs_base_rate"] = f"n/a: no {BASE_RATE_PREDICTOR} replay rows for this window"
            else:
                dates = {str(p["event_time"])[:10] for p in closed}
                ncl = [p for p in _closed(cand) if str(p["event_time"])[:10] in dates]
                if len(ncl) < min_sample or not closed:
                    c["excess_vs_base_rate"] = {"base_n": len(ncl), "suppressed": f"fewer than min_sample={min_sample} base-rate trades on the same dates"}
                else:
                    bm, mine = _mean([_d(p["outcome"]["trade_ret_pct"]) for p in ncl]), _mean([_d(p["outcome"]["trade_ret_pct"]) for p in closed])
                    c["excess_vs_base_rate"] = {"base_n": len(ncl), "base_mean_pct": q6(bm), "cohort_mean_pct": q6(mine), "excess_pct": q6(mine - bm)}
        out.append(c)
    return out


# ---------------------------------------------------------------------------------------------------- database (SELECT only)
def _connect(dsn: str):
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, options="-c default_transaction_read_only=on")
    try:
        who = conn.execute("SELECT current_user AS u").fetchone()["u"]
        if who != roles.name("ro"):
            raise TrackRecordError(f"track_record runs as {roles.name("ro")} only, this connection is {who}: set REGISTRAR_RO_DSN")
    except BaseException:
        conn.close()
        raise
    return conn


def resolve_min_sample(conn, rule_version: int | None = None) -> int:
    row = (conn.execute("SELECT version, params FROM registrar.rules WHERE version = %s", (rule_version,)).fetchone() if rule_version
           else conn.execute("SELECT version, params FROM registrar.rules ORDER BY version DESC LIMIT 1").fetchone())
    if row is None:
        raise TrackRecordError("no rules row: add one (`registrar rules add`); min_sample is yours, there is no default")
    ms = row["params"].get("min_sample")
    if ms is None:
        raise TrackRecordError(f"rules version {row['version']} has no min_sample: add a rules row with min_sample (yours, no default)")
    return int(R.validate(row["params"], stored=True)["min_sample"])


def track_record(dsn: str, *, origin: str | None = None, instance_id: str | None = None, subject: str | None = None,
                 rule_version: int | None = None, replay_mode: str | None = None, predictor_id: str | None = None,
                 min_sample: int | None = None, provenance_present: list[str] | None = None, by_analyst_version: bool = False) -> dict:
    """The read-only track record. `min_sample` normally comes from the rules row; an explicit larger-or-equal value may
    be passed to be stricter, a smaller one than the rules' own is refused."""
    if replay_mode is not None and replay_mode not in MODES:
        raise TrackRecordError(f"replay_mode must be one of {MODES}")
    if origin is not None and origin not in PV.ORIGINS:
        raise TrackRecordError(f"origin must be one of {', '.join(PV.ORIGINS)}")
    if by_analyst_version and replay_mode == "historic_approx":
        raise TrackRecordError("by_analyst_version applies to live_forward cohorts only: historic replays have no Analyst version")
    need = sorted(set(provenance_present or ()))
    if bad := [f for f in need if f not in PV.FIELDS]:
        raise TrackRecordError(f"provenance_present: unknown field(s) {bad}; allowed: {list(PV.FIELDS)}")
    conn = _connect(dsn)
    try:
        floor = resolve_min_sample(conn, rule_version)
        if min_sample is not None and int(min_sample) < floor:
            raise TrackRecordError(f"min_sample={min_sample} is below the rules' own min_sample={floor}")
        ms = int(min_sample) if min_sample is not None else floor
        out = {"notice": NOTICE, "min_sample": ms, "filters": {k: v for k, v in dict(
            origin=origin, instance_id=instance_id, subject=subject, rule_version=rule_version, replay_mode=replay_mode,
            predictor_id=predictor_id, provenance_present=need or None).items() if v is not None}, "cohorts": []}
        if replay_mode in (None, "live_forward"):
            rows = [r for r in _live_rows(conn, origin, instance_id, subject, rule_version) if all(f in (r["provenance_present"] or {}) for f in need)]
            # live_forward = filed no later than the decision cutoff (the same rule `gate check` applies); a lineage ingested after
            # its simulated entry is hindsight: counted nowhere, only its number is shown
            out["cohorts"] += live_cohorts([r for r in rows if r["live_forward"]], min_sample=ms, by_analyst=by_analyst_version)
            out["not_live_forward_excluded"] = sum(not r["live_forward"] for r in rows)
            out["pending_counsel_lineages"] = conn.execute(
                "SELECT count(*) AS n FROM registrar.lineage_rep WHERE NOT counted"
                + (" AND origin = %(o)s" if origin else "") + (" AND instance_id = %(i)s" if instance_id else "")
                + (" AND subject = %(s)s" if subject else ""), {"o": origin, "i": instance_id, "s": subject}).fetchone()["n"]
        if replay_mode in (None, "historic_approx") and origin is None and instance_id is None and rule_version is None and not need:
            out["cohorts"] += _historic(conn, ms, subject, predictor_id)
        return out
    finally:
        conn.close()


def _live_rows(conn, origin, instance_id, subject, rule_version) -> list[dict]:
    where, args = ["TRUE"], {}
    for col, key, val in (("c.origin", "o", origin), ("l.instance_id", "i", instance_id), ("l.subject", "s", subject), ("c.rule_version", "r", rule_version)):
        if val is not None:
            where.append(f"{col} = %({key})s"); args[key] = val
    return conn.execute(
        "SELECT c.lineage_id, c.origin, c.basis, c.rule_version, c.label, c.metric_value, c.trade_ret_pct, c.adjustment, c.bars_asof,"
        " v.success_json->>'metric' AS metric, v.late_filed, (jsonb_array_length(v.data_quality_json) > 0) AS data_quality_json,"
        " (t.decision_cutoff IS NOT NULL AND v.ingest_time <= t.decision_cutoff) AS live_forward, pv.present_json AS provenance_present,"
        " CASE WHEN ai.status = 'unknown' THEN NULL ELSE jsonb_build_object('status', ai.status, 'vendor', ai.vendor, 'model', ai.model,"
        " 'prompt_version', ai.prompt_version, 'prompt_sha256', ai.prompt_sha256) END AS analyst_identity"
        " FROM registrar.counted_outcomes c JOIN registrar.lineages l ON l.id = c.lineage_id"
        " JOIN registrar.thesis_versions v ON v.id = c.version_id"
        " LEFT JOIN registrar.version_provenance pv ON pv.version_id = c.version_id"
        " LEFT JOIN registrar.version_analyst ai ON ai.version_id = c.version_id"
        " JOIN registrar.current_outcomes co ON co.version_id = c.version_id AND co.rule_version = c.rule_version"
        " JOIN registrar.tracking t ON t.id = co.tracking_id WHERE " + " AND ".join(where)
        + " ORDER BY c.lineage_id, c.rule_version", args).fetchall()


def _historic(conn, min_sample: int, subject, predictor_id) -> list[dict]:
    h = conn.execute("SELECT start_date FROM predictor.splits WHERE set_name='holdout' AND kind='holdout' AND window_idx=0").fetchone()
    start = h["start_date"] if h else None
    sql = ("SELECT p.run_id, r.kind, p.predictor_id, p.version, p.params_hash, p.symbol, p.event_time, p.data_quality, p.outcome"
           " FROM predictor.predictions p JOIN predictor.runs r ON r.id = p.run_id WHERE r.kind IN ('replay', 'walkforward_test')")
    rows = [{**{k: v for k, v in r.items() if k != "kind"}, "event_time": r["event_time"].isoformat(),
             "source": "replay" if r["kind"] == "replay" else "walkforward_oos"} for r in conn.execute(sql + " ORDER BY p.run_id, p.id").fetchall()]
    mine = [p for p in rows if (subject is None or p["symbol"] == subject) and (predictor_id is None or p["predictor_id"] == predictor_id)]
    return historic_cohorts(mine, min_sample=min_sample, holdout_start=start,
                            base_rate_rows=[p for p in rows if p["predictor_id"] == BASE_RATE_PREDICTOR and (subject is None or p["symbol"] == subject)])
