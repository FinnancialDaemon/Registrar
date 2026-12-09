"""The go-live gate (docs/plan_postgres_predictor_eval.md sections 7 and 15, docs/registrar.md section 16).

Rules kept here:
  * the gate is a row in registrar.gate, append-only (privilege AND trigger); a change is a NEW row with a reason; the latest row is in force;
  * the code ships NO threshold and no criterion: everything is the user's, validated for shape only (see examples/gate_example.json);
  * `check` prints a status per criterion from stored data and DECIDES NOTHING (no overall pass, no exit code for the result);
  * the gate must be recorded BEFORE results are read: `check` refuses if no gate row exists, or if the gate row's created_at (server
    clock) is later than the first outcome it evaluates (the earliest registrar.outcomes.ingest_time among the in-scope counted lineages);
  * missing data is `INSUFFICIENT DATA`, never a pass; attestation criteria are the user's recorded word and are never auto-passed;
  * arithmetic is registrar-side only, over stored rows (it never imports `predictor`);
  * a Counsel verdict held because its version was not filed yet stays held until `release`: a logged human action (who, when, why;
    a reason is required), an append-only row, never automatic and never expiring; `check` shows each held verdict as held or released;
  * point-in-time cuts use the SERVER-stamped ingest_time of the version only; the client's own clock claim is never read here;
  * provenance the Analysts bundle cannot carry is shown as absent in the check output, never guessed (see provenance.py)."""
from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb

from . import bundle as B
from . import clock, filing, provenance, roles

PASS, FAIL, INSUFFICIENT = "PASS", "FAIL", "INSUFFICIENT DATA"
ATTESTED, NOT_ATTESTED = "ATTESTED", "NOT ATTESTED"
ID_RE = re.compile(r"^[a-z0-9_]{1,60}\Z")
TOP = {"note", "scope", "criteria"}
ORIGINS = B.ORIGINS   # a scope may name any of them; which ones the gate counts is the user's row (no default)
LIVE_FINAL = ("hit", "miss")


class GateError(ValueError):
    """The gate criteria or a gate command is malformed."""


class GateRefused(RuntimeError):
    """`check` refuses to run (no gate recorded, recorded too late, or a tampered row)."""


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# type -> {param: validator}; every parameter is required, none has a default
def _int_ge(lo):
    return lambda v: _is_int(v) and v >= lo


def _num_gt0(v):
    return _is_num(v) and v > 0


_EXCESS = {"gt": _is_num, "z": _num_gt0, "min_n": _int_ge(2)}
TYPES = {
    "min_live_forward_lineages": {"n": _int_ge(1)},
    "min_forward_weeks": {"weeks": _num_gt0},
    "excess_lb_gt_benchmark": _EXCESS,
    "excess_lb_gt_base_rate": _EXCESS,
    "max_drawdown_lt": {"pct": _num_gt0},
    "llm_beats_rule_v0_forward": {},
    "attestation": {"statement": lambda v: isinstance(v, str) and bool(v.strip())},
}


def validate(c) -> dict:
    if not isinstance(c, dict):
        raise GateError("gate criteria must be a JSON object")
    if extra := set(c) - TOP:
        raise GateError(f"unknown key(s): {sorted(extra)}")
    if "note" in c and not isinstance(c["note"], str):
        raise GateError("note must be text")
    sc = c.get("scope")
    if not isinstance(sc, dict) or set(sc) != {"origins"}:
        raise GateError("scope must be {origins: [...]}: which lineage origins the gate counts (your politics, no default)")
    o = sc["origins"]
    if not isinstance(o, list) or not o or any(x not in ORIGINS for x in o) or len(set(o)) != len(o):
        raise GateError(f"scope.origins must be a non-empty list without repeats from {list(ORIGINS)}")
    cr = c.get("criteria")
    if not isinstance(cr, list) or not cr:
        raise GateError("criteria must be a non-empty list: the code ships no criteria and no thresholds")
    seen = set()
    for i, x in enumerate(cr):
        if not isinstance(x, dict):
            raise GateError(f"criteria[{i}] must be an object")
        cid, typ = x.get("id"), x.get("type")
        if not isinstance(cid, str) or not ID_RE.match(cid):
            raise GateError(f"criteria[{i}].id must be lower-case letters, digits and underscores")
        if cid in seen:
            raise GateError(f"duplicate criterion id {cid!r}")
        seen.add(cid)
        if typ not in TYPES:
            raise GateError(f"criteria[{i}] ({cid}): unknown type {typ!r}; one of {sorted(TYPES)}")
        spec = TYPES[typ]
        if extra := set(x) - {"id", "type"} - set(spec):
            raise GateError(f"criteria[{i}] ({cid}): unknown parameter(s) {sorted(extra)}")
        for k, ok in spec.items():
            if k not in x:
                raise GateError(f"criteria[{i}] ({cid}): parameter {k!r} is required (no defaults)")
            if not ok(x[k]):
                raise GateError(f"criteria[{i}] ({cid}): parameter {k!r} is invalid: {x[k]!r}")
    return c


def content_hash(criteria: dict) -> str:
    return B.sha256(criteria)


# ---------------------------------------------------------------------------------------------------- arithmetic (pure)
def excess_lb(values: list, z: Decimal) -> dict:
    """Mean and the normal-approximation lower bound mean - z * sd / sqrt(n) (sample sd). Needs n >= 2."""
    n = len(values)
    mean = sum(values, Decimal(0)) / n
    sd = Decimal(str(statistics.stdev([float(v) for v in values])))
    return {"n": n, "mean": mean, "sd": sd, "lb": mean - z * sd / Decimal(n).sqrt()}


def max_drawdown(returns: list) -> Decimal:
    """Largest peak-to-trough fall of the cumulative sum of per-trade returns (percentage points of ONE position's notional:
    every trade has the same notional, so the curve is the sum). The peak starts at 0."""
    cum, peak, dd = Decimal(0), Decimal(0), Decimal(0)
    for r in returns:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return dd


@dataclass
class Result:
    id: str
    type: str
    status: str
    detail: str


@dataclass
class Report:
    gate_id: int
    created_at: datetime
    reason: str
    rule_version: int
    first_outcome_at: datetime | None
    results: list = field(default_factory=list)
    excluded_not_live: int = 0
    held: list = field(default_factory=list)          # held Counsel verdicts: dicts (instance_id, outbox_id, reason, released_by, released_at, release_reason)
    provenance: dict = field(default_factory=dict)    # field -> (present, absent) over the in-scope counted lineages


def _d(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def evaluate(criteria: dict, rows: list, now: datetime, attestations: dict) -> list:
    """rows: counted lineages (one representative outcome each) with keys lineage_id, origin, label, live_forward, filed_at (server ingest_time),
    trade_ret_pct, excess_after_costs_pct, exit_date. attestations: {criterion_id: (attested, note, at)} for the gate in force."""
    origins = set(criteria["scope"]["origins"])
    scoped = [r for r in rows if r["origin"] in origins]
    live = [r for r in scoped if r["live_forward"]]
    graded = [r for r in live if r["label"] in LIVE_FINAL]
    out = []
    for c in criteria["criteria"]:
        t = c["type"]
        if t == "attestation":
            a = attestations.get(c["id"])
            if a and a[0]:
                out.append(Result(c["id"], t, ATTESTED, f"user attested {a[2]:%Y-%m-%d}: {a[1]}  [{c['statement']}]"))
            else:
                out.append(Result(c["id"], t, NOT_ATTESTED, f"waiting for the user's attestation: {c['statement']}"))
        elif not live:
            why = f"{len(scoped)} counted lineage(s) in scope, none live_forward (not live_forward = filed after the decision cutoff)" if scoped \
                else "no counted lineage with a label of record in scope"
            out.append(Result(c["id"], t, INSUFFICIENT, why))
        elif t == "min_live_forward_lineages":
            n = len(graded)
            if n == 0:
                out.append(Result(c["id"], t, INSUFFICIENT, f"no graded (hit or miss) live_forward lineage yet; {len(live)} live_forward with another label"))
            else:
                out.append(Result(c["id"], t, PASS if n >= c["n"] else FAIL, f"{n} graded live_forward lineage(s) counted once, required {c['n']}"))
        elif t == "min_forward_weeks":
            first = min(r["filed_at"] for r in live)
            weeks = (now - first).total_seconds() / (7 * 86400)
            out.append(Result(c["id"], t, PASS if weeks >= c["weeks"] else FAIL, f"{weeks:.1f} weeks since the first live_forward lineage (server ingest time) ({first:%Y-%m-%d}), required {c['weeks']}"))
        elif t == "excess_lb_gt_benchmark":
            vals = [_d(r["excess_after_costs_pct"]) for r in graded if r["excess_after_costs_pct"] is not None]
            if len(vals) < c["min_n"]:
                out.append(Result(c["id"], t, INSUFFICIENT, f"{len(vals)} lineage(s) with an excess return after costs, fewer than min_n={c['min_n']}"))
            else:
                s = excess_lb(vals, _d(c["z"]))
                out.append(Result(c["id"], t, PASS if s["lb"] > _d(c["gt"]) else FAIL,
                                  f"n={s['n']} mean {s['mean']:.3f} pct, lower bound {s['lb']:.3f} (z={c['z']}) vs required > {c['gt']}"))
        elif t == "excess_lb_gt_base_rate":
            out.append(Result(c["id"], t, INSUFFICIENT, "no forward base-rate series is stored on the registrar side: null_random exists only as "
                              "historic_approx replay in schema predictor, never merged with live_forward; never passed"))
        elif t == "max_drawdown_lt":
            closed = sorted((r for r in live if r["trade_ret_pct"] is not None and r["exit_date"] is not None), key=lambda r: (r["exit_date"], r["lineage_id"]))
            if not closed:
                out.append(Result(c["id"], t, INSUFFICIENT, "no closed live_forward trade yet"))
            else:
                dd = max_drawdown([_d(r["trade_ret_pct"]) for r in closed])
                out.append(Result(c["id"], t, PASS if dd < _d(c["pct"]) else FAIL,
                                  f"max drawdown {dd:.3f} points of one position's notional over {len(closed)} closed trade(s) (net of costs), required < {c['pct']}"))
        elif t == "llm_beats_rule_v0_forward":
            out.append(Result(c["id"], t, INSUFFICIENT, "no forward rule_v0 rows exist: replay rows are historic_approx only and the filing format has no rule_v0 origin; never passed"))
    return out


# ---------------------------------------------------------------------------------------------------- storage
def add(dsn: str, criteria: dict, reason: str) -> int:
    validate(criteria)
    if not isinstance(reason, str) or not reason.strip():
        raise GateError("a reason is required for every gate row (a change is a new row with a reason)")
    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute("INSERT INTO registrar.gate (criteria_json, content_hash, reason) VALUES (%s,%s,%s) RETURNING id",
                         (Jsonb(criteria), content_hash(criteria), reason)).fetchone()[0]


def _row(r) -> dict:
    return {"id": r[0], "created_at": r[1], "criteria": r[2], "content_hash": r[3], "reason": r[4]}


def latest(conn):
    r = conn.execute("SELECT id, created_at, criteria_json, content_hash, reason FROM registrar.gate ORDER BY id DESC LIMIT 1").fetchone()
    return _row(r) if r else None


def all_rows(conn) -> list:
    return [_row(r) for r in conn.execute("SELECT id, created_at, criteria_json, content_hash, reason FROM registrar.gate ORDER BY id")]


def require_gate(g):
    if g is None:
        raise GateRefused("no gate is recorded: `registrar gate set --from FILE --reason TEXT` first. The gate must exist before any result is read")
    return g


def attest(dsn: str, criterion_id: str, attested: bool, note: str) -> int:
    if not isinstance(note, str) or not note.strip():
        raise GateError("a note (your own words) is required for an attestation")
    with psycopg.connect(dsn, autocommit=True) as c:
        g = require_gate(latest(c))
        crit = {x["id"]: x for x in g["criteria"]["criteria"]}.get(criterion_id)
        if crit is None or crit["type"] != "attestation":
            raise GateError(f"{criterion_id!r} is not an attestation criterion of gate {g['id']}")
        return c.execute("INSERT INTO registrar.gate_attestations (gate_id, criterion_id, attested, note) VALUES (%s,%s,%s,%s) RETURNING id",
                         (g["id"], criterion_id, attested, note)).fetchone()[0]


def _attestations(conn, gate_id) -> dict:
    out = {}
    for cid, ok, note, at in conn.execute("SELECT criterion_id, attested, note, ingest_time FROM registrar.gate_attestations WHERE gate_id = %s ORDER BY id", (gate_id,)):
        out[cid] = (ok, note, at)
    return out


_ROWS_SQL = """
SELECT r.lineage_id, r.origin, o.label, o.trade_ret_pct, v.ingest_time, t.decision_cutoff, t.outcome_json, v.success_json,
       (SELECT min(x.ingest_time) FROM registrar.outcomes x WHERE x.version_id = o.version_id AND x.rule_version = o.rule_version),
       p.present_json
FROM registrar.lineage_rep r
JOIN registrar.current_outcomes o ON o.version_id = r.version_id AND o.rule_version = %s
JOIN registrar.thesis_versions v ON v.id = r.version_id
LEFT JOIN registrar.version_provenance p ON p.version_id = r.version_id
JOIN registrar.tracking t ON t.id = o.tracking_id
WHERE r.counted AND r.origin = ANY(%s)"""


def load_rows(conn, rule_version: int, origins: list, instance_id: str | None = None) -> tuple[list, datetime | None]:
    """Counted lineages' representative outcomes -> (rows for `evaluate`, earliest outcome ingest_time among them)."""
    sql, args = _ROWS_SQL, [rule_version, list(origins)]
    if instance_id:
        sql += " AND r.instance_id = %s"
        args.append(instance_id)
    rows, first = [], None
    for lid, origin, label, ret, filed, cutoff, oj, succ, first_ing, prov in conn.execute(sql + " ORDER BY r.lineage_id", args):
        first = first_ing if first is None else min(first, first_ing)
        live = cutoff is not None and filed <= cutoff      # server ingest_time, never the client's claim
        oj = oj or {}
        exit_d = ((oj.get("exit") or {}).get("date"))
        rows.append({"lineage_id": lid, "origin": origin, "label": label, "live_forward": live, "filed_at": filed, "provenance": prov or {},
                     "trade_ret_pct": ret, "excess_after_costs_pct": _excess_after_costs(oj, succ),
                     "exit_date": datetime.fromisoformat(exit_d).date() if exit_d else None})
    return rows, first


def _excess_after_costs(oj: dict, success: dict):
    """The excess return over the thesis's benchmark at its success window (from the tracking point, gross), minus the cost drag
    of the trade (gross - net round trip: slippage and commission). None when any piece is missing."""
    gross, net = oj.get("gross_ret_pct"), oj.get("trade_ret_pct")
    w = (success or {}).get("window_sessions")
    if gross is None or net is None or w is None:
        return None
    pt = next((p for p in oj.get("tracking", []) if p.get("session") == w), None)
    if not pt or pt.get("excess_pct") is None:
        return None
    return _d(pt["excess_pct"]) - (_d(gross) - _d(net))


def check(conn, *, rule_version: int, instance_id: str | None = None, now: datetime | None = None) -> Report:
    g = require_gate(latest(conn))
    if content_hash(g["criteria"]) != g["content_hash"]:
        raise GateRefused(f"gate {g['id']}: content_hash does not match its criteria_json: the row was altered")
    validate(g["criteria"])
    rows, first = load_rows(conn, rule_version, g["criteria"]["scope"]["origins"], instance_id)
    if first is not None and g["created_at"] > first:
        raise GateRefused(f"gate {g['id']} was recorded at {g['created_at']:%Y-%m-%d %H:%M:%S}Z, after the first outcome it evaluates "
                          f"({first:%Y-%m-%d %H:%M:%S}Z): a gate must exist before results are read, so this check will not run. "
                          "Results already exist; record criteria before the next batch of outcomes, or use the earlier gate's rows (`gate show --all`)")
    now = now or clock.now()
    rep = Report(g["id"], g["created_at"], g["reason"], rule_version, first)
    rep.excluded_not_live = sum(1 for r in rows if r["origin"] in g["criteria"]["scope"]["origins"] and not r["live_forward"])
    rep.results = evaluate(g["criteria"], rows, now, _attestations(conn, g["id"]))
    rep.held = held_verdicts(conn, instance_id)
    scoped = [r for r in rows if r["origin"] in g["criteria"]["scope"]["origins"]]
    rep.provenance = {f: (sum(f in r["provenance"] for r in scoped), sum(f not in r["provenance"] for r in scoped)) for f in provenance.FIELDS}
    return rep


def format_report(rep: Report) -> str:
    lines = [f"gate {rep.gate_id} (recorded {rep.created_at:%Y-%m-%d %H:%M}Z: {rep.reason}); rule_version {rep.rule_version}; "
             f"first outcome {'none' if rep.first_outcome_at is None else format(rep.first_outcome_at, '%Y-%m-%d %H:%M') + 'Z'}"]
    for r in rep.results:
        lines.append(f"{r.status:17} {r.id}: {r.detail}")
    if rep.excluded_not_live:
        lines.append(f"note: {rep.excluded_not_live} counted lineage(s) are not live_forward (filed after the decision cutoff) and are left out of every count")
    for h in rep.held:
        if h["released_by"]:
            lines.append(f"held verdict {h['instance_id']} #{h['outbox_id']}: released by {h['released_by']} at {h['released_at']:%Y-%m-%d %H:%M}Z: {h['release_reason']}")
        else:
            lines.append(f"held verdict {h['instance_id']} #{h['outbox_id']}: HELD, not released (a human must run `registrar gate release`): {h['reason']}")
    n_held = sum(1 for h in rep.held if not h["released_by"])
    if rep.held:
        lines.append(f"held verdicts: {n_held} held, {len(rep.held) - n_held} released; a held verdict is in no count until released")
    if rep.provenance:
        lines.append("provenance over the in-scope counted lineages (absent = not carried or not given; never guessed): "
                     + "; ".join(f"{f} {'absent' if pr == 0 else format(pr, 'd') + ' present'}" + (f" ({ab} absent)" if pr and ab else "")
                                 for f, (pr, ab) in rep.provenance.items()))
    lines.append("this check decides nothing: no overall result is computed; the decision is yours")
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------------- held verdicts
LEGACY_LABEL = "applied before 0021 (auto)"    # a held row the old retry applied by itself: an event, no release row


def held_verdicts(conn, instance_id: str | None = None) -> list:
    """Every counsel_verdict filing that was held (version not filed when it arrived), with its release if a human logged one."""
    sql = ("SELECT f.instance_id, f.outbox_id, f.reason, "
           "COALESCE(r.released_by, CASE WHEN e.id IS NOT NULL THEN %s END), COALESCE(r.ingest_time, e.ingest_time), COALESCE(r.reason, e.reason) "
           "FROM registrar.filings f LEFT JOIN registrar.filing_releases r ON r.filing_id = f.id "
           "LEFT JOIN LATERAL (SELECT x.id, x.ingest_time, x.reason FROM registrar.filing_events x WHERE x.filing_id = f.id ORDER BY x.id LIMIT 1) e ON true "
           "WHERE f.kind = 'counsel_verdict' AND f.status = 'held'"
           + (" AND f.instance_id = %s" if instance_id else "") + " ORDER BY f.instance_id, f.outbox_id")
    keys = ("instance_id", "outbox_id", "reason", "released_by", "released_at", "release_reason")
    return [dict(zip(keys, r)) for r in conn.execute(sql, (LEGACY_LABEL, instance_id) if instance_id else (LEGACY_LABEL,))]


def release(dsn: str, instance_id: str, outbox_id: int, by: str, reason: str, *, os_user: str | None = None) -> int:
    """Release a held Counsel verdict: a logged HUMAN action (the CLI insists on a terminal). Records who, when (server clock) and
    why in the append-only registrar.filing_releases, then applies the verdict (a filing_event, never an update). Refused without a
    name and a reason, when the verdict's version is still not filed, when it is not held, or when it was released already.
    The ingest path never calls this and never applies a held verdict by itself. Returns the release id.
    `dsn` must be the registrar_release role's: the database refuses this INSERT to every other role (migration 0022)."""
    if not isinstance(by, str) or not by.strip():
        raise GateError("who releases is required (--by): a release is a human's logged decision")
    if not isinstance(reason, str) or not reason.strip():
        raise GateError("a reason is required for a release (--reason)")
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (filing.LOCK_KEY,))
        f = conn.execute("SELECT id, source_thesis_id, payload, row_hash, kind, status FROM registrar.filings WHERE instance_id = %s AND outbox_id = %s",
                         (instance_id, outbox_id)).fetchone()
        if f is None or f[4] != "counsel_verdict" or f[5] != "held":
            raise GateError(f"{instance_id} #{outbox_id} is not a held Counsel verdict: nothing to release")
        if conn.execute("SELECT 1 FROM registrar.filing_releases WHERE filing_id = %s", (f[0],)).fetchone() or \
                conn.execute("SELECT 1 FROM registrar.filing_events WHERE filing_id = %s", (f[0],)).fetchone():
            raise GateError(f"{instance_id} #{outbox_id} was released already")
        now = clock.now()
        row = B.Row(outbox_id, f[1], "counsel_verdict", f[2], B.parse_time(f[2]["at"], "at"), f[3])
        _, v = filing._verdict_checks(conn, instance_id, outbox_id, f[1], row, now)
        if v is None:
            raise GateError(f"version of thesis {f[1]} is not filed yet: nothing to attach the verdict to; release it after the freeze has been ingested")
        rid = conn.execute("INSERT INTO registrar.filing_releases (filing_id, released_by, os_user, reason) VALUES (%s,%s,%s,%s) RETURNING id",
                           (f[0], by.strip(), os_user, reason.strip())).fetchone()[0]
        filing._apply_held(conn, f[0], outbox_id, f[1], f[2], instance_id, now, filing.IngestResult(instance_id, ""),
                           row_hash=f[3], reason=f"released by {by.strip()}: {reason.strip()}")
        conn.commit()
    return rid


# ---------------------------------------------------------------------------------------------------- CLI block (wired in cli.py)
def add_parser(sub, parser_class):
    g = sub.add_parser("gate").add_subparsers(dest="sub", required=True, parser_class=parser_class)
    gs = g.add_parser("set"); gs.add_argument("--from", dest="src", required=True); gs.add_argument("--reason", required=True)
    gw = g.add_parser("show"); gw.add_argument("--all", action="store_true")
    ga = g.add_parser("attest"); ga.add_argument("criterion"); ga.add_argument("--note", required=True); ga.add_argument("--revoke", action="store_true")
    gr = g.add_parser("release"); gr.add_argument("--instance", required=True); gr.add_argument("--filing", type=int, required=True, help="outbox id of the held verdict")
    gr.add_argument("--by", required=True); gr.add_argument("--reason", required=True)
    gc = g.add_parser("check"); gc.add_argument("--rule-version", type=int); gc.add_argument("--instance")


def run(ns, dsn: str) -> int:
    from pathlib import Path
    if ns.sub == "set":
        criteria = json.loads(Path(ns.src).expanduser().read_text())
        gid = add(dsn, criteria, ns.reason)
        print(f"gate {gid} recorded (hash {content_hash(criteria)[:12]}); it decides nothing, `registrar gate check` prints the status of each criterion")
        with psycopg.connect(dsn, autocommit=True) as c:
            n = c.execute("SELECT count(*) FROM registrar.outcomes").fetchone()[0]
        if n:
            print(f"WARN: {n} outcome row(s) already exist; `gate check` refuses a gate recorded after the first outcome it evaluates")
        return 0
    if ns.sub == "release":
        import getpass
        from . import cli
        if not cli._stdin_is_tty():
            print("REFUSED: a held verdict is released by a human at a terminal; this command refuses a pipe, a cron job or an agent session")
            return 1
        try:
            os_user = getpass.getuser()
        except Exception:  # noqa: BLE001
            os_user = None
        from . import cli, config
        try:
            rdsn = config.dsn("release")
        except config.ReleaseConfigError as e:
            print(f"REFUSED: {e}")
            return 1
        if not rdsn:
            print(f"REFUSED: releasing a held verdict needs its own database role: put REGISTRAR_RELEASE_DSN ({roles.name('release')} connection string) in "
                  f"{config.release_env_path()} (mode 600), or export it for this command. It is never read from db.env and never falls back to "
                  "REGISTRAR_DSN; " + roles.name('app') + " cannot release. See docs/usage.md section 4a.")
            return 1
        typed = cli._tty_confirm(f"Release held verdict #{ns.filing} of {ns.instance}? Type the filing number ({ns.filing}) to confirm: ")
        if typed != str(ns.filing):
            print("REFUSED: confirmation not given at the terminal (the filing number must be typed at /dev/tty); nothing was released")
            return 1
        rid = release(rdsn, ns.instance, ns.filing, ns.by, ns.reason, os_user=os_user)
        print(f"release {rid}: verdict #{ns.filing} of {ns.instance} released by {ns.by} and applied; the next `filing ingest` of its row returns the receipt")
        return 0
    if ns.sub == "attest":
        aid = attest(dsn, ns.criterion, not ns.revoke, ns.note)
        print(f"attestation {aid}: {ns.criterion} {'retracted' if ns.revoke else 'attested'} (your words, recorded)")
        return 0
    with psycopg.connect(dsn, autocommit=True) as c:
        if ns.sub == "show":
            rows = all_rows(c) if ns.all else [r for r in [latest(c)] if r]
            if not rows:
                print("no gate yet: `registrar gate set --from FILE --reason TEXT` (see examples/gate_example.json; every value is yours)")
            for r in rows:
                ok = "ok" if content_hash(r["criteria"]) == r["content_hash"] else "MISMATCH"
                print(f"gate {r['id']} ({r['created_at']:%Y-%m-%d %H:%M}Z) hash {r['content_hash'][:12]} {ok}: {r['reason']}\n  {json.dumps(r['criteria'], sort_keys=True)}")
            return 0
        from . import rules
        rv = rules.get(c, ns.rule_version)[0]
        try:
            rep = check(c, rule_version=rv, instance_id=ns.instance)
        except GateRefused as e:
            print(f"REFUSED: {e}")
            return 1
        print(format_report(rep))
        return 0
