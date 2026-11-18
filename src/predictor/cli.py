"""predictor CLI: replay | walkforward | report | trials | holdout. Exit codes: 0 ok, 1 refused or failed, 2 usage.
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
from .holdout import HoldoutSealed, Seal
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
    r = sub.add_parser("report")
    r.add_argument("--config", required=True)
    r.add_argument("--predictor")
    r.add_argument("--from", dest="start", type=date.fromisoformat)
    r.add_argument("--to", dest="end", type=date.fromisoformat)
    r.add_argument("--json", action="store_true")
    r.add_argument("--out")
    t = sub.add_parser("trials")
    t.add_argument("action", choices=("list", "show"))
    t.add_argument("id", nargs="?", type=int)
    t.add_argument("--predictor")
    h = sub.add_parser("holdout")
    h.add_argument("action", choices=("open", "status"))
    h.add_argument("--predictor", required=True)
    h.add_argument("--version")
    h.add_argument("--config")
    h.add_argument("--reason")
    h.add_argument("--i-know-this-is-another-peek", dest="peek", action="store_true",
                   help="required when the window was opened before (by any predictor, any version, legacy rows included)")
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


def _report(a, store, fetch) -> int:
    """Read-only. min_sample, benchmark, costs, base-rate predictor and calibration bins come from the config."""
    from . import report as rp
    cfg = json.loads(Path(a.config).read_text())
    rc = cfg.get("report") or {}
    if rc.get("min_sample") is None:
        raise ValueError("report.min_sample is required in the config (the user's politics; no default)")
    preds = [p for p in store.report_predictions() if a.predictor in (None, p["predictor_id"])
             and (a.start is None or p["event_time"] >= a.start.isoformat()) and (a.end is None or p["event_time"] <= a.end.isoformat())]
    h = store.holdout()
    holdout = {"start": h[0], "end": h[1]} if h else None
    keys = {rp.hold_key(p) for p in preds}   # one store call per distinct key, not per prediction
    opened = {k for k in keys if store.holdout_opened(*k)}
    vis = [p for p in preds if rp.visible(p, holdout, opened)]
    bench, bars = cfg.get("benchmark"), None
    if bench and vis:
        need = max(max(str((p["outcome"].get(k) or {}).get("date") or p["event_time"]) for k in ("exit", "entry")) for p in vis)
        everyone_open = all(rp.hold_key(p) in opened for p in vis)
        seal = Seal(h[0], h[1], everyone_open) if h else None
        cap = date.fromisoformat(need)
        if seal and seal.closed:
            cap = min(cap, seal.last_open_day())
        bars = pit.Source(fetch or pit.fetcher_from_env(), seal=seal).series(bench, cap)
    rep = rp.build_report(preds, min_sample=rc["min_sample"], benchmark=bench, benchmark_bars=bars, trials=store.trials(),
                          rule=cfg.get("rule"), holdout=holdout, opened=opened,
                          base_rate_predictor=rc.get("base_rate_predictor", "null_random"),
                          calibration_bins=rc.get("calibration_bins"), opens=store.holdout_opens())
    text = rp.render_json(rep) if a.json else rp.render_text(rep)
    if a.out:
        Path(a.out).write_text(text)
    print(text, end="")
    return 0


def _holdout(a, store, pred) -> int:
    """open/status are keyed by the hash of the predictor code and of the config params (a change is a new predictor)."""
    if a.action == "open" and not (a.reason or "").strip():
        print("usage: holdout open needs --reason TEXT", file=sys.stderr)
        return 2
    if not a.config:
        print("usage: holdout needs --config FILE (the params hash comes from it)", file=sys.stderr)
        return 2
    ver, ch = a.version or pred.version, pred.code_hash
    ph = pred.params_hash(json.loads(Path(a.config).read_text())["params"][pred.id])
    opens = store.holdout_opens()
    if a.action == "status":
        legacy = sum(1 for r in store.holdout_log() if r["code_hash"] is None)
        print(f"window: {store.holdout()}; {a.predictor} {ver} code {ch[:10]} params {ph[:10]}")
        print(f"opens of this window: {opens} ({legacy} legacy unhashed); every open after the first is another look at the same window")
        print(f"opened for current code+params: {store.holdout_opened(a.predictor, ver, ch, ph)}")
        for l in (r for r in store.holdout_log() if r["predictor_id"] == a.predictor):
            if l["code_hash"] is None:
                state = "legacy version-keyed row, opens nothing"
            else:
                state = "current" if (l["version"], l["code_hash"], l["params_hash"]) == (ver, ch, ph) else "other hash"
            print(f"  {l['ingest_time']} {l['version']} code {str(l['code_hash'])[:10]} params {str(l['params_hash'])[:10]} "
                  f"by {l['opened_by']}: {l['reason']} [{state}]")
        return 0
    if opens and not a.peek:
        print(f"FAIL: the sealed window was already opened {opens} time(s) (any predictor, legacy rows included); another open is another peek "
              "at the same window. Repeat with --i-know-this-is-another-peek if you mean it")
        return 1
    store.open_holdout(a.predictor, ver, ch, ph, a.reason, getpass.getuser())
    print(f"holdout opened for {a.predictor} {ver} code {ch[:10]} params {ph[:10]} (logged; once per code+params hash)")
    return 0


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
    if a.cmd == "report":
        return _report(a, store, fetch)
    pred = get(a.predictor)
    if a.cmd == "holdout":
        return _holdout(a, store, pred)
    cfg = json.loads(Path(a.config).read_text())
    if "holdout" in cfg:
        store.ensure_holdout(date.fromisoformat(cfg["holdout"]["start"]), date.fromisoformat(cfg["holdout"]["end"]))
    ph = pred.params_hash(cfg["params"][pred.id]) if a.cmd == "replay" else None   # walk-forward picks params per window: stays sealed
    seal = make_seal(store, pred.id, pred.version, pred.code_hash, ph)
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
