"""Offline replay (mode historic_approx, predictor schema only). Deterministic: no clock, no randomness outside the
predictor's own seeded draw; to_json() is canonical and byte-identical on rerun."""
import json
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from labelling import LabellingError, Rule, Success, bar, simulate
from labelling.model import D, q6

from . import pit
from .contract import canonical, sha
from .holdout import HoldoutSealed

WEAKNESSES = ("historic_approx: restated bars and split effects are not reproduced; bars are cut by event time, not by ingest time",
              "price-only: no news in replay (news history exists only from the crawler's start)",
              "the universe is a plain list: survivorship bias unless it includes names that later left")


@dataclass(frozen=True)
class Universe:
    entries: tuple   # (symbol, valid_from|None, valid_to|None)

    def to_list(self):
        return [[s, f.isoformat() if f else None, t.isoformat() if t else None] for s, f, t in self.entries]


def load_universe(path) -> Universe:
    """Plain file: `SYMBOL [valid_from [valid_to]]` per line (ISO dates), `#` comments. No import of any other repo."""
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].split()
        if not line:
            continue
        d = [date.fromisoformat(x) for x in line[1:3]]
        out.append((line[0].upper(), d[0] if len(d) > 0 else None, d[1] if len(d) > 1 else None))
    return Universe(tuple(out))


def summarize(preds: list[dict]) -> dict:
    status: dict[str, int] = {}
    rets, hit, miss = [], 0, 0
    for p in preds:
        o = p["outcome"]
        status[o["status"]] = status.get(o["status"], 0) + 1
        if o["status"] == "closed" and o["trade_ret_pct"] is not None:
            rets.append(Decimal(o["trade_ret_pct"]))
        hit += o["label"] == "hit"
        miss += o["label"] == "miss"
    n = len(rets)
    return {"n_predictions": len(preds), "status": dict(sorted(status.items())), "n_closed": n,
            "mean_trade_ret_pct": q6(sum(rets) / n) if n else None,
            "hit": hit, "miss": miss, "hit_rate": q6(Decimal(hit) / (hit + miss)) if hit + miss else None}


@dataclass
class ReplayResult:
    meta: dict
    predictions: list
    counts: dict
    summary: dict
    trial_id: int | None = None
    trial_count: int | None = None
    run_id: int | None = None

    def to_json(self) -> str:
        return json.dumps({**self.meta, "counts": self.counts, "summary": self.summary, "predictions": self.predictions},
                          sort_keys=True, separators=(",", ":"))


def replay(predictor, params: dict, universe: Universe, start: date, end: date, *, rule: Rule, source: pit.Source,
           store, step: int = 1, benchmark: str | None = None, kind: str = "replay", seal=None) -> ReplayResult:
    seal = seal or source.seal
    if seal:
        seal.check(end, "replay window")
    if step < 1 or start > end:
        raise ValueError("bad window or step")
    metric = params.get("success_metric", "return")
    if metric == "excess_return" and not benchmark:
        raise ValueError("success_metric excess_return needs a benchmark (an input; there is no default)")
    bench = _bars(source, benchmark, end) if metric == "excess_return" else []
    counts = {"signals": 0, "skipped_busy": 0, "no_next_session": 0, "bad_bars": 0, "no_data_symbols": []}
    preds = []
    for sym, vfrom, vto in sorted(universe.entries, key=lambda e: (e[0], e[1] or date.min, e[2] or date.max)):
        series = source.series(sym, end)
        if not series:
            counts["no_data_symbols"].append(sym)
            continue
        gb = [(r["ts"], bar(r["ts"], r["open"], r["high"], r["low"], r["close"])) if _ok(r) else None for r in series]
        counts["bad_bars"] += sum(g is None for g in gb)
        bars = [g[1] for g in gb if g]
        keys = [b.date for b in bars]
        lo, hi = max(start, vfrom or start), min(end, vto or end)
        days = [r["ts"] for r in series if lo <= r["ts"] <= hi][::step]
        busy = None
        for t in days:
            if busy and t < busy:
                counts["skipped_busy"] += 1
                continue
            bundle = {"symbol": sym, "as_of": t, "mode": pit.HISTORIC, "data_quality": pit.QUALITY[pit.HISTORIC],
                      "bars": source.bars(sym, t, pit.HISTORIC)}
            for th in predictor.predict(bundle, params):
                i = bisect_left(keys, t)
                if i + 1 >= len(keys) or keys[i] != t:
                    counts["no_next_session"] += 1
                    continue
                counts["signals"] += 1
                first = keys[i + 1]
                s = th["success"]
                try:
                    o = simulate(bars=bars[i + 1:], plan=th["plan"], rule=rule, direction=th["direction"], first_session=first,
                                 ref_price=th["ref_price"], success=Success(s["metric"], D(s["threshold_pct"]), s["window_sessions"]),
                                 benchmark_bars=[b for b in bench if b.date >= first], bars_asof=end.isoformat())
                except LabellingError as e:
                    raise ValueError(f"grading failed for {sym} {t}: {e}") from None
                od = o.to_dict()
                if o.status == "closed":
                    busy = o.exit.date
                elif o.status in ("open", "pending"):
                    busy = end
                preds.append({"symbol": sym, "event_time": t.isoformat(), "replay_mode": pit.HISTORIC,
                              "data_quality": bundle["data_quality"], "predictor_id": th["predictor_id"],
                              "version": th["version"], "params_hash": th["params_hash"], "code_hash": th["code_hash"],
                              "rule_version": rule.rule_version, "thesis": th, "outcome": od})
    preds.sort(key=lambda p: (p["symbol"], p["event_time"]))
    ph = predictor.params_hash(params)
    meta = {"mode": pit.HISTORIC, "predictor_id": predictor.id, "version": predictor.version, "params_hash": ph,
            "code_hash": predictor.code_hash, "window": [start.isoformat(), end.isoformat()], "step": step,
            "universe": universe.to_list(), "rule_version": rule.rule_version, "benchmark": benchmark,
            "weaknesses": list(WEAKNESSES)}
    res = ReplayResult(meta, preds, counts, summarize(preds))
    in_seal = bool(seal and start <= seal.end and end >= seal.start)
    res.trial_id = store.log_trial({
        "predictor_id": predictor.id, "version": predictor.version, "params_hash": ph, "code_hash": predictor.code_hash,
        "params": params, "kind": "holdout" if in_seal else kind, "universe_hash": sha(canonical(universe.to_list())),
        "window_start": start, "window_end": end, "result": {"summary": res.summary, "counts": counts}})
    res.trial_count = store.trial_count()
    res.run_id = store.save_run(kind, {"params": params, "window": meta["window"]}, preds)
    return res


def _ok(r) -> bool:
    return min(r["open"], r["high"], r["low"], r["close"]) > 0 and r["high"] >= max(r["open"], r["close"]) and r["low"] <= min(r["open"], r["close"])


def _bars(source, sym, end):
    return [bar(r["ts"], r["open"], r["high"], r["low"], r["close"]) for r in source.series(sym, end) if _ok(r)]
