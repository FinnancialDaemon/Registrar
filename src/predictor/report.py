"""The evaluation table of plan section 5, computed from stored replay / walk-forward output. PURE: no database, no
network, no clock; every politics value (min_sample, benchmark, cost model, calibration bins, the base-rate predictor)
is an argument. Deterministic: same input, same text.

Input row (one stored prediction): predictor_id, version, params_hash, symbol, event_time (ISO), source ('replay' |
'walkforward_oos'), run_id, replay_mode, thesis, outcome (labelling Outcome.to_dict()).

Definitions (all stated in the rendered report):
- cohort = (predictor_id, version, source, replay_mode, params_hash); walkforward_oos merges params_hash (the score of
  record concatenates out-of-sample windows chosen with different params).
- lineage: one (symbol, event_time) per cohort; a rerun replaces, never adds (the highest run_id wins).
- n = hit + miss; below min_sample only counts are shown.
- returns are trade_ret_pct (net of the user's slippage and commission), per equal notional.
- benchmark return of a trade = benchmark open on the entry date to benchmark close on the exit date (no costs on it).
- base rate = mean trade_ret_pct of the base-rate predictor's closed trades whose event_time is one of the cohort's
  closed-trade event dates.
- max drawdown: closed trades ordered by exit date, cumulative sum of returns (pct points of one notional), largest
  peak-to-trough fall, the peak starting at 0.
"""
import json
import statistics
from datetime import date
from decimal import Decimal

from labelling.model import q6

from .replay import WEAKNESSES

Z_DEFAULT = Decimal("1.959964")
STATUSES = ("closed", "open", "pending", "not_triggered", "no_data")
LABEL = "historic_approx (never counted in the live record; never merged with live_forward)"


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


def _med(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def hold_key(p: dict) -> tuple:
    return (p["predictor_id"], p["version"], p.get("code_hash"), p.get("params_hash"))


def visible(p: dict, holdout, opened) -> bool:
    """False when the row touches the sealed holdout (event, entry, exit or data date on or after its start) and the
    holdout was not opened for this predictor version + code hash + params hash."""
    if not holdout or hold_key(p) in opened:
        return True
    start, o = _day(holdout["start"]), p["outcome"]
    dates = [p["event_time"], o.get("bars_asof")] + [(o.get(k) or {}).get("date") for k in ("entry", "exit")] \
        + [t.get("date") for t in o.get("tracking") or []]
    return all(_day(x) < start for x in dates if x)


def _dedupe(rows):
    last = {}
    for p in sorted(rows, key=lambda r: r.get("run_id") or 0):
        last[(p["symbol"], str(p["event_time"])[:10])] = p
    return [last[k] for k in sorted(last)]


def _closed(rows):
    return [p for p in rows if p["outcome"]["status"] == "closed" and p["outcome"].get("trade_ret_pct") is not None]


def _bench_map(bars):
    return {str(r["ts"])[:10]: r for r in (bars or [])}


def _excess_bench(closed, bars, min_sample, z):
    bm, ex, missing = _bench_map(bars), [], 0
    for p in closed:
        o = p["outcome"]
        a, b = bm.get(str(o["entry"]["date"])[:10]), bm.get(str(o["exit"]["date"])[:10])
        if not a or not b:
            missing += 1
            continue
        ao = _d(a["open"])
        ex.append(_d(o["trade_ret_pct"]) - (_d(b["close"]) - ao) / ao * 100)
    out = {"n": len(ex), "missing_benchmark_bars": missing}
    if len(ex) < min_sample or not ex:
        out["suppressed"] = f"fewer than min_sample={min_sample} trades with benchmark bars"
        return out
    mean = _mean(ex)
    out["mean_pct"] = q6(mean)
    if len(ex) > 1:
        se = Decimal(str(statistics.stdev([float(x) for x in ex]))) / Decimal(len(ex)).sqrt()
        out["ci_pct"] = [q6(mean - z * se), q6(mean + z * se)]
    return out


def _excess_base(cohort_closed, nulls, min_sample):
    dates = {str(p["event_time"])[:10] for p in cohort_closed}
    rows = []
    for key, nrows in nulls:
        ncl = [p for p in _closed(nrows) if str(p["event_time"])[:10] in dates]
        r = {"base": key, "base_n": len(ncl)}
        if len(ncl) < min_sample or not ncl:
            r["suppressed"] = f"fewer than min_sample={min_sample} base-rate trades on the same dates"
        else:
            bm = _mean([_d(p["outcome"]["trade_ret_pct"]) for p in ncl])
            mine = _mean([_d(p["outcome"]["trade_ret_pct"]) for p in cohort_closed])
            r.update(base_mean_pct=q6(bm), cohort_mean_pct=q6(mine), excess_pct=q6(mine - bm))
        rows.append(r)
    return rows


def _calibration(graded, bins, min_sample, z):
    if not graded or any(p["thesis"].get("confidence") is None for p in graded):
        return "skipped: no stated confidence in these predictions (the shipped predictors state none)"
    if not bins:
        return "skipped: no calibration_bins configured (report.calibration_bins in the config)"
    edges, out = [Decimal(str(b)) for b in bins], []
    for i in range(len(edges) - 1):
        lo, hi, last = edges[i], edges[i + 1], i == len(edges) - 2
        sel = [p for p in graded if lo <= _d(p["thesis"]["confidence"]) and (_d(p["thesis"]["confidence"]) < hi or (last and _d(p["thesis"]["confidence"]) == hi))]
        row = {"bin": [str(lo), str(hi)], "n": len(sel)}
        if len(sel) < min_sample or not sel:
            row["suppressed"] = f"fewer than min_sample={min_sample}"
        else:
            h = sum(p["outcome"]["label"] == "hit" for p in sel)
            row.update(stated_mean=q6(_mean([_d(p["thesis"]["confidence"]) for p in sel])), observed=q6(Decimal(h) / len(sel)),
                       observed_ci=[q6(x) for x in wilson(h, len(sel), z)])
        out.append(row)
    return out


def _universe_note(trials, key, base_key):
    def hashes(k):
        return {t.get("universe_hash") for t in trials if t["predictor_id"] == k[0] and t["version"] == k[1]
                and (k[4] == "*" or t.get("params_hash") == k[4]) and t.get("kind") in ("replay", "walkforward_test")}
    a, b = hashes(key), hashes(base_key)
    return None if (a & b) or not a or not b else "WARNING: the base-rate trials list a different universe than this cohort"


def _no_bars_symbols(trials, pid, ver, ph, src, predicted) -> list:
    """Symbols with no bars up to the cohort's trial window end. Replay cohort: its replay trials. Walk-forward cohort:
    only the last fold (latest window_end), since earlier folds end before later IPOs. Never a name predicted in the cohort."""
    kinds = ("walkforward_test",) if src == "walkforward_oos" else ("replay",)
    ts = [t for t in trials if t["predictor_id"] == pid and t["version"] == ver and t.get("kind", kinds[0]) in kinds
          and (ph == "*" or t.get("params_hash") == ph)]
    if src == "walkforward_oos" and ts:
        last = max(str(t.get("window_end") or "") for t in ts)
        ts = [t for t in ts if str(t.get("window_end") or "") == last]
    return sorted({s for t in ts for s in ((t.get("result") or {}).get("counts") or {}).get("no_data_symbols", [])}
                  - set(predicted))


def build_report(preds, *, min_sample, benchmark=None, benchmark_bars=None, trials=(), rule=None, holdout=None,
                 opened=(), base_rate_predictor="null_random", calibration_bins=None, z=Z_DEFAULT, opens=None) -> dict:
    if min_sample is None or int(min_sample) < 1:
        raise ValueError("min_sample is required (a positive integer, the user's politics; there is no default)")
    min_sample, z, opened = int(min_sample), _d(z), set(opened)
    trials = list(trials)
    rows = [p for p in preds if visible(p, holdout, opened)]
    groups: dict[tuple, list] = {}
    for p in rows:
        src = p.get("source", "replay")
        key = (p["predictor_id"], p["version"], src, p.get("replay_mode", "historic_approx"),
               p["params_hash"] if src == "replay" else "*")
        groups.setdefault(key, []).append(p)
    cohorts_rows = {k: _dedupe(v) for k, v in groups.items()}
    nulls_by_src = {}
    for k, v in sorted(cohorts_rows.items()):
        if k[0] == base_rate_predictor:
            nulls_by_src.setdefault(k[2], []).append((k, v))
    out = []
    for key in sorted(cohorts_rows):
        rws = cohorts_rows[key]
        pid, ver, src, mode, ph = key
        status = {s: sum(p["outcome"]["status"] == s for p in rws) for s in STATUSES}
        hit = sum(p["outcome"]["label"] == "hit" for p in rws)
        miss = sum(p["outcome"]["label"] == "miss" for p in rws)
        c = {"predictor_id": pid, "version": ver, "source": src, "replay_mode": mode, "params_hash": ph,
             "n_lineages": len(rws), "status": {k: v for k, v in status.items() if v},
             "n_graded": hit + miss,
             "trials": sum(1 for t in trials if t["predictor_id"] == pid and t["version"] == ver),
             "no_data_symbols": _no_bars_symbols(trials, pid, ver, ph, src, {p["symbol"] for p in rws})}
        closed = _closed(rws)
        c["suppressed"] = c["n_graded"] < min_sample
        if c["suppressed"]:
            c["suppressed_reason"] = f"n={c['n_graded']} graded lineages is below min_sample={min_sample}: counts only"
            out.append(c)
            continue
        c["hit"], c["miss"] = hit, miss   # shown only above min_sample: hit+miss counts alone would give away the rate
        c["hit_rate"] = q6(Decimal(hit) / (hit + miss))
        c["hit_ci"] = [q6(x) for x in wilson(hit, hit + miss, z)]
        c["n_closed"] = len(closed)
        if len(closed) >= min_sample:
            rets, order = [_d(p["outcome"]["trade_ret_pct"]) for p in closed], sorted(
                closed, key=lambda p: (str(p["outcome"]["exit"]["date"]), p["symbol"], str(p["event_time"])))
            c["expectancy_pct"] = q6(_mean(rets))
            cum = peak = dd = Decimal(0)
            for p in order:
                cum += _d(p["outcome"]["trade_ret_pct"])
                peak = max(peak, cum)
                dd = max(dd, peak - cum)
            c["max_drawdown_pct"] = q6(dd)
            days = [(_day(p["outcome"]["exit"]["date"]) - _day(p["outcome"]["entry"]["date"])).days for p in closed]
            c["holding_days_mean"] = q6(Decimal(sum(days)) / len(days))
            c["holding_days_median"] = q6(_med([Decimal(x) for x in days]))
            if not benchmark or benchmark_bars is None:
                c["excess_vs_benchmark"] = "n/a: no benchmark given (an input; there is no default)"
            else:
                c["excess_vs_benchmark"] = _excess_bench(closed, benchmark_bars, min_sample, z)
            if pid == base_rate_predictor:
                c["excess_vs_base_rate"] = "n/a: this cohort is the base rate"
            else:
                nulls = nulls_by_src.get(src, [])
                if not nulls:
                    c["excess_vs_base_rate"] = f"n/a: no {base_rate_predictor} cohort in the stored output"
                else:
                    c["excess_vs_base_rate"] = _excess_base(closed, nulls, min_sample)
                    for r, (nk, _) in zip(c["excess_vs_base_rate"], nulls):
                        r["base"] = f"{nk[0]} {nk[1]} {nk[4][:10]}"
                        w = _universe_note(trials, key, nk)
                        if w:
                            r["warning"] = w
        else:
            c["returns"] = f"suppressed: {len(closed)} closed trades is below min_sample={min_sample}"
        c["calibration"] = _calibration([p for p in rws if p["outcome"]["label"] in ("hit", "miss")], calibration_bins,
                                        min_sample, z)
        out.append(c)
    per_pred = {}
    for t in trials:
        per_pred[f"{t['predictor_id']} {t['version']}"] = per_pred.get(f"{t['predictor_id']} {t['version']}", 0) + 1
    return {"label": LABEL, "weaknesses": list(WEAKNESSES), "min_sample": min_sample, "benchmark": benchmark,
            "cost_model": {k: (rule or {}).get(k) for k in ("rule_version", "slippage_bps", "commission_per_order", "notional")},
            "trials": {"total": len(trials), "by_predictor": dict(sorted(per_pred.items()))},
            "holdout": {"sealed": bool(holdout), "opens": opens, "opened": sorted(f"{a} {b} code {str(c)[:10]} params {str(d)[:10]}" for a, b, c, d in opened)},
            "cohorts": out}


def _p(x, nd=2):
    return "n/a" if x is None else format(Decimal(x).quantize(Decimal(1).scaleb(-nd)), "f")


def render_text(rep: dict) -> str:
    L = [f"PREDICTOR REPORT   mode: {rep['label']}", f"trials logged: {rep['trials']['total']} total "
         f"({', '.join(f'{k}: {v}' for k, v in rep['trials']['by_predictor'].items()) or 'none'}); "
         "selection among many trials inflates any headline below",
         f"min_sample={rep['min_sample']}  benchmark={rep['benchmark'] or 'none'}",
         "cost model (returns are net, per equal notional): " + " ".join(f"{k}={v}" for k, v in rep["cost_model"].items()),
         "sealed holdout: rows touching it are withheld per predictor code+params hash unless `predictor holdout open` was run for that hash"
         + (f" (opened: {', '.join(rep['holdout']['opened'])})" if rep["holdout"]["opened"] else ""),
         *([f"opens of the sealed window: {rep['holdout']['opens']} (legacy unhashed rows included); each open after the first is another look at the same window"]
           if rep["holdout"].get("opens") is not None else []), ""]
    for c in rep["cohorts"]:
        L.append(f"== {c['predictor_id']} {c['version']}  source={c['source']}  replay_mode={c['replay_mode']}  "
                 f"params={c['params_hash'][:10]}  trials(predictor)={c['trials']}")
        L.append("   lineages (counted once): %d   status: %s   graded n=%d%s" % (
            c["n_lineages"], ", ".join(f"{k} {v}" for k, v in c["status"].items()) or "none", c["n_graded"],
            "" if c["suppressed"] else " (hit %d, miss %d)" % (c["hit"], c["miss"])))
        L.append(f"   not_triggered: {c['status'].get('not_triggered', 0)}   no_data: {c['status'].get('no_data', 0)}"
                 + (f"   no_data symbols (no bars up to the trial window end): {', '.join(c['no_data_symbols'])}" if c["no_data_symbols"] else ""))
        if c["suppressed"]:
            L += [f"   suppressed: {c['suppressed_reason']}", ""]
            continue
        L.append(f"   hit rate {_p(Decimal(c['hit_rate']) * 100)}%  Wilson 95% [{_p(Decimal(c['hit_ci'][0]) * 100)}%, "
                 f"{_p(Decimal(c['hit_ci'][1]) * 100)}%]  n={c['n_graded']}")
        if "returns" in c:
            L.append(f"   returns {c['returns']}")
        else:
            L.append(f"   expectancy {_p(c['expectancy_pct'])}% per trade   max drawdown {_p(c['max_drawdown_pct'])} pct points"
                     f"   holding days mean {_p(c['holding_days_mean'])} median {_p(c['holding_days_median'])}")
            eb = c["excess_vs_benchmark"]
            if isinstance(eb, str):
                L.append(f"   excess vs benchmark: {eb}")
            elif "suppressed" in eb:
                L.append(f"   excess vs benchmark {rep['benchmark']}: suppressed ({eb['suppressed']}; n={eb['n']})")
            else:
                ci = f"  95% [{_p(eb['ci_pct'][0])}, {_p(eb['ci_pct'][1])}]" if "ci_pct" in eb else ""
                L.append(f"   excess vs benchmark {rep['benchmark']}: mean {_p(eb['mean_pct'])}% n={eb['n']}{ci}"
                         + (f"  ({eb['missing_benchmark_bars']} without benchmark bars)" if eb["missing_benchmark_bars"] else ""))
            eb = c["excess_vs_base_rate"]
            if isinstance(eb, str):
                L.append(f"   excess vs base rate: {eb}")
            for r in ([] if isinstance(eb, str) else eb):
                if "suppressed" in r:
                    L.append(f"   excess vs base rate ({r['base']}): suppressed ({r['suppressed']}; base n={r['base_n']})")
                else:
                    L.append(f"   excess vs base rate ({r['base']}, same dates): cohort {_p(r['cohort_mean_pct'])}% vs base "
                             f"{_p(r['base_mean_pct'])}% (n={r['base_n']}) = {_p(r['excess_pct'])}%")
                if "warning" in r:
                    L.append(f"   {r['warning']}")
        cal = c["calibration"]
        if isinstance(cal, str):
            L.append(f"   calibration {cal}")
        else:
            for b in cal:
                L.append(f"   calibration bin [{b['bin'][0]}, {b['bin'][1]}] n={b['n']}: " + (
                    f"suppressed ({b['suppressed']})" if "suppressed" in b else
                    f"stated {_p(b['stated_mean'], 3)} observed {_p(b['observed'], 3)}"))
        L.append("")
    if not rep["cohorts"]:
        L += ["no cohorts: nothing stored (or everything is withheld)", ""]
    L.append("Known weaknesses (historic_approx):")
    L += [f"  - {w}" for w in rep["weaknesses"]]
    L.append("  - a replay is a research hint, never evidence for going live; the gate (plan section 7) is the user's")
    return "\n".join(L) + "\n"


def render_json(rep: dict) -> str:
    return json.dumps(rep, sort_keys=True, indent=1)
