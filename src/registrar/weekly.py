"""`registrar report weekly [--days N]`: a plain-text weekly summary.

Read-only by construction, like track_record: it connects only as
`registrar_ro` (REGISTRAR_RO_DSN; any other role is refused), opens the
session read-only and issues SELECT statements only. The formatting is
pure (`format_weekly`, `real_result`) over row dicts and tested without a
database; the SQL is Postgres-only.

Sections (Spanish headings): open shadow trades with their state, theses
graded in the last N days, counts by origin, Counsel verdict and
recommendation.action (one representative version per lineage), and
real fills beside the simulated result where real fills exist.
R-multiple: labelling stores no risk per trade (no stop distance in the
outcome), so it is printed as n/a, never computed here.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row

from . import clock, roles

RO_ROLE = "registrar_ro"      # plain default; the role required is roles.name("ro") (setting role_prefix)
NA = "n/a"
R_NOTE = ("R-multiple: n/a (labelling no guarda el riesgo por operacion; "
          "no se calcula)")


class WeeklyError(RuntimeError):
    pass


def _pct(v) -> str:
    return NA if v is None else f"{Decimal(str(v)):+.2f}%"


def _num(v) -> str:
    return NA if v is None else f"{Decimal(str(v)).normalize():f}"


def real_result(fills, direction: str) -> dict:
    """Average entry and exit, quantities, fees and the gross return on
    the closed quantity (sign by direction) over ACTIVE fills (dicts with
    kind, quantity, price, fees). Net = gross minus the closed quantity's
    fees (exit fees plus the closed share of entry fees) as a percent of
    the closed entry cost; `fees` is every fee reported. Pure."""
    eq = xq = ecost = xval = efees = xfees = Decimal(0)
    for f in fills:
        q, p = Decimal(str(f["quantity"])), Decimal(str(f["price"]))
        fee = Decimal(str(f.get("fees") or 0))
        if f["kind"] == "entry":
            eq += q
            ecost += q * p
            efees += fee
        else:
            xq += q
            xval += q * p
            xfees += fee
    fees = efees + xfees
    avg_in = ecost / eq if eq else None
    avg_out = xval / xq if xq else None
    gross = net = None
    if avg_in and avg_out:
        sign = 1 if direction == "long" else -1
        gross = sign * (avg_out - avg_in) / avg_in * 100
        # only the closed share of the entry fees belongs to the closed
        # quantity (review 2026-11-21); exit fees are all closed
        closed_fees = xfees + efees * min(xq, eq) / eq
        net = gross - closed_fees / (avg_in * xq) * 100
    return {"entry_qty": eq, "exit_qty": xq, "open_qty": eq - xq,
            "avg_entry": avg_in, "avg_exit": avg_out, "fees": fees,
            "gross_ret_pct": gross, "net_ret_pct": net}


def _counts(title, values) -> list[str]:
    c = Counter(v if v is not None else "none" for v in values)
    if not c:
        return [f"  {title}: (sin tesis)"]
    body = ", ".join(f"{k} {n}" for k, n in sorted(c.items()))
    return [f"  {title}: {body}  (n={sum(c.values())})"]


def format_weekly(d: dict) -> str:
    """d: days, now (datetime), rule_version, open (rows), graded (rows),
    lineages (rows with origin, verdict, action), real (rows: lineage
    with direction, sim_label, sim_ret_pct, fills list)."""
    out = [f"INFORME SEMANAL  (ultimos {d['days']} dias hasta "
           f"{d['now']:%Y-%m-%d %H:%M}Z, rule_version "
           f"{d.get('rule_version') or NA})",
           "Registro, no instruccion: nada aqui decide ni ordena.", ""]

    out.append("== Operaciones simuladas abiertas ==")
    if not d["open"]:
        out.append("  (ninguna)")
    for r in d["open"]:
        out.append(
            f"  lineage {r['lineage_id']} {r['subject']} v{r['version']} "
            f"{r['direction']} {r['origin']}: estado {r['status']}, "
            f"entrada {r.get('entry_date') or NA} @ "
            f"{_num(r.get('entry_price'))}, MFE {_pct(r.get('mfe_pct'))}, "
            f"MAE {_pct(r.get('mae_pct'))}")
    out.append("")

    out.append(f"== Tesis calificadas en los ultimos {d['days']} dias ==")
    if not d["graded"]:
        out.append("  (ninguna)")
    for r in d["graded"]:
        counted = "contada" if r.get("counted") else "no contada"
        out.append(
            f"  lineage {r['lineage_id']} {r['subject']} v{r['version']} "
            f"{r['origin']}: {r['label']}, barrera "
            f"{r.get('barrier') or NA}, retorno {_pct(r.get('trade_ret_pct'))}"
            f", metrica {_pct(r.get('metric_value'))} ({counted})")
    out.append("  " + R_NOTE)
    out.append("")

    out.append("== Conteos (una version representativa por tesis) ==")
    lins = d["lineages"]
    out += _counts("por origen", [x["origin"] for x in lins])
    out += _counts("por veredicto de Counsel", [x["verdict"] for x in lins])
    out += _counts("por recomendacion (action)", [x["action"] for x in lins])
    graded_ids = {r["lineage_id"] for r in d["graded"] if r.get("counted")}
    out += _counts(f"calificadas ({d['days']} dias) por origen",
                   [x["origin"] for x in lins
                    if x["lineage_id"] in graded_ids])
    out.append("")

    out.append("== Real frente a simulado ==")
    if not d["real"]:
        out.append("  (sin fills reales reportados)")
    for r in d["real"]:
        res = real_result(r["fills"], r["direction"])
        out.append(
            f"  lineage {r['lineage_id']} {r['subject']} v{r['version']} "
            f"{r['direction']}: real entrada {_num(res['entry_qty'])} @ "
            f"{_num(res['avg_entry'] and round(res['avg_entry'], 6))}, "
            f"salida {_num(res['exit_qty'])} @ "
            f"{_num(res['avg_exit'] and round(res['avg_exit'], 6))}, "
            f"abierta {_num(res['open_qty'])}, comisiones "
            f"{_num(res['fees'])}, retorno bruto "
            f"{_pct(res['gross_ret_pct'])}, neto {_pct(res['net_ret_pct'])}"
            f" | simulado {r.get('sim_label') or NA} "
            f"{_pct(r.get('sim_ret_pct'))}")
    if d["real"]:
        out.append("  Real y simulado se muestran por separado; "
                   "nunca se mezclan.")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------- database
def _connect(dsn: str):
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                           options="-c default_transaction_read_only=on")
    try:
        who = conn.execute("SELECT current_user AS u").fetchone()["u"]
        if who != roles.name("ro"):
            raise WeeklyError(f"report weekly runs as {roles.name("ro")} only, this "
                              f"connection is {who}: set REGISTRAR_RO_DSN")
    except BaseException:
        conn.close()
        raise
    return conn


OPEN_SQL = """
SELECT l.id AS lineage_id, l.subject, l.origin, v.version, v.direction,
       t.status, t.entry_date, t.entry_price, t.mfe_pct, t.mae_pct
FROM registrar.current_tracking t
JOIN registrar.sim_orders s ON s.id = t.sim_order_id
JOIN registrar.thesis_versions v ON v.id = s.version_id
JOIN registrar.lineages l ON l.id = v.lineage_id
WHERE t.rule_version = %(rv)s AND t.status IN ('open', 'pending')
ORDER BY l.id, v.version
"""

GRADED_SQL = """
SELECT l.id AS lineage_id, l.subject, l.origin, v.version, o.label,
       o.barrier, o.trade_ret_pct, o.metric_value,
       (r.version_id = o.version_id AND r.counted) AS counted
FROM registrar.current_outcomes o
JOIN registrar.thesis_versions v ON v.id = o.version_id
JOIN registrar.lineages l ON l.id = v.lineage_id
JOIN registrar.lineage_rep r ON r.lineage_id = l.id
WHERE o.rule_version = %(rv)s
  AND o.ingest_time >= now() - make_interval(days => %(days)s)
ORDER BY o.ingest_time, l.id
"""

LINEAGES_SQL = """
SELECT r.lineage_id, r.origin,
       (SELECT c.verdict FROM registrar.counsel_verdicts c
        WHERE c.version_id = r.version_id ORDER BY c.id DESC LIMIT 1)
         AS verdict,
       v.content_json->'recommendation'->>'action' AS action
FROM registrar.lineage_rep r
JOIN registrar.thesis_versions v ON v.id = r.version_id
ORDER BY r.lineage_id
"""

REAL_SQL = """
SELECT f.lineage_id, l.subject, v.version, v.direction, f.version_id,
       f.kind, f.quantity, f.price, f.fees,
       (SELECT t.label FROM registrar.current_tracking t
        JOIN registrar.sim_orders s ON s.id = t.sim_order_id
        WHERE s.version_id = f.version_id AND t.rule_version = %(rv)s)
         AS sim_label,
       (SELECT t.trade_ret_pct FROM registrar.current_tracking t
        JOIN registrar.sim_orders s ON s.id = t.sim_order_id
        WHERE s.version_id = f.version_id AND t.rule_version = %(rv)s)
         AS sim_ret_pct
FROM registrar.active_real_fills f
JOIN registrar.lineages l ON l.id = f.lineage_id
JOIN registrar.thesis_versions v ON v.id = f.version_id
ORDER BY f.lineage_id, f.version_id, f.filled_at, f.id
"""


def group_real(rows) -> list[dict]:
    """One entry per (lineage, version relied on) with its fills. Pure."""
    out: dict = {}
    for r in rows:
        key = (r["lineage_id"], r["version_id"])
        g = out.setdefault(key, {k: r[k] for k in (
            "lineage_id", "subject", "version", "direction", "sim_label",
            "sim_ret_pct")} | {"fills": []})
        g["fills"].append({k: r[k] for k in (
            "kind", "quantity", "price", "fees")})
    return list(out.values())


def weekly(dsn: str, days: int = 7, rule_version: int | None = None) -> str:
    if not isinstance(days, int) or not 1 <= days <= 366:
        raise WeeklyError("--days must be an integer from 1 to 366")
    with _connect(dsn) as c:
        rv = rule_version or c.execute(
            "SELECT max(version) AS v FROM registrar.rules").fetchone()["v"]
        a = {"rv": rv, "days": days}
        data = {
            "days": days, "now": clock.now(),
            "rule_version": rv,
            "open": c.execute(OPEN_SQL, a).fetchall() if rv else [],
            "graded": c.execute(GRADED_SQL, a).fetchall() if rv else [],
            "lineages": c.execute(LINEAGES_SQL).fetchall(),
            "real": group_real(c.execute(REAL_SQL, a).fetchall()),
        }
    return format_weekly(data)
