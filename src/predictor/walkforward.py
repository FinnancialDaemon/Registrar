"""Walk-forward: params chosen on the train window only, scored on the next window; the score of record is the
concatenation of the out-of-sample windows. Window lengths and the objective are the user's (inputs)."""
import calendar
import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from labelling.model import q6

from .contract import canonical, sha
from .replay import Universe, replay, summarize

OBJECTIVES = ("mean_trade_ret", "hit_rate")


@dataclass(frozen=True)
class Window:
    idx: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date


def add_months(d: date, m: int) -> date:
    y, mo = divmod(d.month - 1 + m, 12)
    y, mo = d.year + y, mo + 1
    return date(y, mo, min(d.day, calendar.monthrange(y, mo)[1]))


def make_windows(start: date, end: date, train_months: int, test_months: int, step_months: int) -> list[Window]:
    if min(train_months, test_months, step_months) < 1:
        raise ValueError("train_months, test_months and step_months must be >= 1")
    if step_months < test_months:
        raise ValueError("step_months must be >= test_months: overlapping test windows would count the same "
                         "out-of-sample days more than once in the score of record")
    out, k = [], 0
    while True:
        ts = add_months(start, k * step_months)
        te = add_months(ts, train_months) - timedelta(days=1)
        xs = te + timedelta(days=1)
        xe = add_months(xs, test_months) - timedelta(days=1)
        if xe > end:
            return out
        out.append(Window(k, ts, te, xs, xe))
        k += 1


@dataclass
class WalkForwardResult:
    meta: dict
    windows: list
    oos_predictions: list
    summary: dict
    trial_count: int | None = None
    _train: dict = None
    _test: dict = None

    def window_predictions(self, w):
        return self._test.get(w["idx"], [])

    def train_predictions(self, w):
        return self._train.get(w["idx"], [])

    def to_json(self) -> str:
        return json.dumps({**self.meta, "windows": self.windows, "summary": self.summary,
                           "oos_predictions": self.oos_predictions}, sort_keys=True, separators=(",", ":"))


def _score(summary: dict, objective: str, min_sample: int):
    if summary["n_closed"] < min_sample:
        return None
    v = summary["mean_trade_ret_pct"] if objective == "mean_trade_ret" else summary["hit_rate"]
    return None if v is None else Decimal(v)


def walkforward(predictor, grid: list[dict], universe: Universe, start: date, end: date, *, rule, source, store,
                objective: str, min_sample: int, train_months: int, test_months: int, step_months: int,
                benchmark: str | None = None) -> WalkForwardResult:
    if objective not in OBJECTIVES:
        raise ValueError(f"objective must be one of {OBJECTIVES}")
    if not grid:
        raise ValueError("the parameter grid is empty")
    if source.seal and source.seal.closed:
        end = min(end, source.seal.last_open_day())
    wins = make_windows(start, end, train_months, test_months, step_months)
    set_name = "wf-" + sha(canonical([start.isoformat(), end.isoformat(), train_months, test_months, step_months]))[:12]
    store.save_splits(set_name, [r for w in wins for r in (
        {"kind": "train", "window_idx": w.idx, "start_date": w.train_start, "end_date": w.train_end},
        {"kind": "test", "window_idx": w.idx, "start_date": w.test_start, "end_date": w.test_end})])
    hashes = [predictor.params_hash(g) for g in grid]
    out, oos, train, test = [], [], {}, {}
    for w in wins:
        scores, best = {}, None
        train[w.idx] = []
        for g, h in zip(grid, hashes):
            r = replay(predictor, g, universe, w.train_start, w.train_end, rule=rule, source=source, store=store,
                       benchmark=benchmark, kind="walkforward_train")
            train[w.idx] += r.predictions
            sc = _score(r.summary, objective, min_sample)
            scores[h] = q6(sc) if sc is not None else None
            if sc is not None and (best is None or sc > best[0]):
                best = (sc, g, h)
        rec = {"idx": w.idx, "train_start": w.train_start.isoformat(), "train_end": w.train_end.isoformat(),
               "test_start": w.test_start.isoformat(), "test_end": w.test_end.isoformat(),
               "train_scores": scores, "chosen_params_hash": best[2] if best else None,
               "chosen_params": best[1] if best else None}
        test[w.idx] = []
        if best:
            r = replay(predictor, best[1], universe, w.test_start, w.test_end, rule=rule, source=source, store=store,
                       benchmark=benchmark, kind="walkforward_test")
            test[w.idx] = r.predictions
            oos += r.predictions
        out.append(rec)
    meta = {"mode": "historic_approx", "predictor_id": predictor.id, "version": predictor.version,
            "code_hash": predictor.code_hash, "grid_hashes": hashes, "objective": objective, "min_sample": min_sample,
            "window_months": [train_months, test_months, step_months], "range": [start.isoformat(), end.isoformat()],
            "rule_version": rule.rule_version, "benchmark": benchmark, "splits_set": set_name}
    res = WalkForwardResult(meta, out, oos, summarize(oos), _train=train, _test=test)
    res.trial_count = store.trial_count()
    return res
