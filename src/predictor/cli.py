"""predictor CLI: replay | walkforward | trials | holdout. Exit codes: 0 ok, 1 refused or failed, 2 usage.
All politics (rule costs, parameters, grid, window lengths, holdout dates, benchmark) come from the --config JSON file."""
import argparse
import getpass
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from labelling import LabellingError, Rule
from registrar import config as rconfig

from . import pit
from .holdout import HoldoutSealed
from .registry import get
from .replay import load_universe, replay
from .store import HoldoutAlreadyOpened, PgStore, make_seal
from .walkforward import walkforward


def _rule(cfg: dict) -> Rule:
    r = cfg["rule"]
    return Rule(r["rule_version"], Decimal(str(r["slippage_bps"])), Decimal(str(r["commission_per_order"])),
                Decimal(str(r["notional"])), tuple(r["track_sessions"]), r["adjustment"])


def _parser():
    p = argparse.ArgumentParser(prog="predictor")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("replay", "walkforward"):
        s = sub.add_parser(name)
        s.add_argument("--predictor", required=True)
        s.add_argument("--config", required=True)
        s.add_argument("--universe", required=True)
        s.add_argument("--from", dest="start", required=True, type=date.fromisoformat)
        s.add_argument("--to", dest="end", required=True, type=date.fromisoformat)
        if name == "replay":
            s.add_argument("--step", type=int, default=1)
            s.add_argument("--out")
        else:
            s.add_argument("--out")
    t = sub.add_parser("trials")
    t.add_argument("action", choices=("list", "show"))
    t.add_argument("id", nargs="?", type=int)
    t.add_argument("--predictor")
    h = sub.add_parser("holdout")
    h.add_argument("action", choices=("open", "status"))
    h.add_argument("--predictor", required=True)
    h.add_argument("--version")
    h.add_argument("--reason")
    return p


def _trials_line(store, pid, ver):
    return f"trials logged: {store.trial_count()} total ({pid} {ver}: {store.trial_count(pid, ver)})"


def main(argv=None, *, store=None, fetch=None) -> int:
    try:
        a = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:
        return int(e.code or 0)
    if store is None:
        dsn = rconfig.dsn("predictor")
        if not dsn:
            print("FAIL: set REGISTRAR_PREDICTOR_DSN (predictor_app connection string)")
            return 1
        store = PgStore(dsn)
    try:
        return _run(a, store, fetch)
    except (ValueError, KeyError, HoldoutSealed, HoldoutAlreadyOpened, pit.PitError, LabellingError) as e:
        print(f"FAIL: {e.__class__.__name__}: {e}")
        return 1


def _run(a, store, fetch) -> int:
    if a.cmd == "trials":
        if a.action == "list":
            for t in store.trials(a.predictor):
                print(f"{t['id']:>5} {t['kind']:<18} {t['predictor_id']} {t['version']} {t['params_hash'][:10]} "
                      f"{t['window_start']}..{t['window_end']}")
            print(f"total trials: {store.trial_count(a.predictor)}")
        else:
            row = next((t for t in store.trials() if t["id"] == a.id), None)
            if not row:
                print(f"FAIL: no trial {a.id}")
                return 1
            print(json.dumps(row, indent=1, default=str))
        return 0
    pred = get(a.predictor)
    if a.cmd == "holdout":
        ver = a.version or pred.version
        if a.action == "status":
            print(f"window: {store.holdout()}; opened for {a.predictor} {ver}: {store.holdout_opened(a.predictor, ver)}")
            return 0
        if not (a.reason or "").strip():
            print("usage: holdout open needs --reason TEXT", file=sys.stderr)
            return 2
        store.open_holdout(a.predictor, ver, a.reason, getpass.getuser())
        print(f"holdout opened for {a.predictor} {ver} (logged; once per version)")
        return 0
    cfg = json.loads(Path(a.config).read_text())
    if "holdout" in cfg:
        store.ensure_holdout(date.fromisoformat(cfg["holdout"]["start"]), date.fromisoformat(cfg["holdout"]["end"]))
    seal = make_seal(store, pred.id, pred.version)
    if seal is None:
        print("FAIL: no sealed holdout defined (put holdout.start/end in the config)")
        return 1
    source = pit.Source(fetch or pit.fetcher_from_env(), seal=seal)
    universe, rule, bench = load_universe(a.universe), _rule(cfg), cfg.get("benchmark")
    if a.cmd == "replay":
        r = replay(pred, cfg["params"][pred.id], universe, a.start, a.end, rule=rule, source=source, store=store,
                   step=a.step, benchmark=bench)
        if a.out:
            Path(a.out).write_text(r.to_json())
        print(f"mode: historic_approx   {pred.id} {pred.version} params {r.meta['params_hash'][:10]}   {a.start}..{a.end}")
        print(f"summary: {json.dumps(r.summary, sort_keys=True)}")
        print(f"counts: {json.dumps(r.counts, sort_keys=True)}")
        print(_trials_line(store, pred.id, pred.version))
        return 0
    w = cfg["walkforward"]
    r = walkforward(pred, w["grid"][pred.id], universe, a.start, a.end, rule=rule, source=source, store=store,
                    objective=w["objective"], min_sample=int(w["min_sample"]), train_months=int(w["train_months"]),
                    test_months=int(w["test_months"]), step_months=int(w["step_months"]), benchmark=bench)
    if a.out:
        Path(a.out).write_text(r.to_json())
    print(f"mode: historic_approx   walk-forward {pred.id} {pred.version}: {len(r.windows)} windows")
    for x in r.windows:
        print(f"  w{x['idx']} test {x['test_start']}..{x['test_end']} chosen {str(x['chosen_params_hash'])[:10]}")
    print(f"out-of-sample (score of record): {json.dumps(r.summary, sort_keys=True)}")
    print(_trials_line(store, pred.id, pred.version))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
