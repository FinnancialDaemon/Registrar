"""`registrar doctor`: read-only checks. FAIL = a safety claim or the setup is broken; WARN = attention; OK = verified."""
from dataclasses import dataclass

import psycopg

from . import config
from .migrate import available


@dataclass
class Result:
    status: str  # OK | WARN | FAIL
    name: str
    detail: str = ""


def run() -> list[Result]:
    out: list[Result] = []
    app = config.dsn("app")
    if not app:
        return [Result("FAIL", "config", "no REGISTRAR_DSN (registrar_app connection string): env or <home>/secrets/db.env")]
    try:
        with psycopg.connect(app, autocommit=True, connect_timeout=5) as c:
            who = c.execute("SELECT current_user").fetchone()[0]
            out.append(Result("OK", "connect", f"as {who}"))
            out += _checks(c, who)
    except psycopg.Error as e:
        return out + [Result("FAIL", "connect", e.__class__.__name__)]
    ro = config.dsn("ro")
    if ro:
        try:
            with psycopg.connect(ro, autocommit=True, connect_timeout=5) as c:
                n = c.execute("SELECT count(*) FROM registrar.job_runs WHERE status <> 'ok' "
                              "AND finished_at > now() - interval '7 days'").fetchone()[0]
                out.append(Result("WARN" if n else "OK", "jobs", f"{n} non-ok job runs in the last 7 days"))
        except psycopg.Error as e:
            out.append(Result("FAIL", "connect ro", e.__class__.__name__))
    else:
        out.append(Result("WARN", "config", "no REGISTRAR_RO_DSN: job_runs not checked"))
    return out


def _checks(c, who: str) -> list[Result]:
    out: list[Result] = []
    schemas = {r[0] for r in c.execute("SELECT nspname FROM pg_namespace WHERE nspname IN ('registrar','predictor')")}
    missing = {"registrar", "predictor"} - schemas
    if missing:
        return [Result("FAIL", "schemas", f"missing {sorted(missing)}: run `registrar migrate`")]
    out.append(Result("OK", "schemas", "registrar, predictor"))
    applied = {r[0] for r in c.execute("SELECT version FROM registrar.schema_migrations")}
    pending = [v for v, _, _ in available() if v not in applied]
    out.append(Result("FAIL", "migrations", f"pending {pending}: run `registrar migrate`") if pending
               else Result("OK", "migrations", f"{len(applied)} applied"))
    tables = [r[0] for r in c.execute(
        "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'registrar' AND c.relkind IN ('r','p')")]
    bad = []
    for t in tables:
        trig = {r[0] for r in c.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = %s::regclass AND NOT tgisinternal", (t,))}
        if not {"no_update_delete", "no_truncate"} <= trig:
            bad.append(f"{t}: missing trigger")
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            if c.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, priv)).fetchone()[0]:
                bad.append(f"{t}: {who} holds {priv}")
    out.append(Result("FAIL", "append-only", "; ".join(bad)) if bad
               else Result("OK", "append-only", f"{len(tables)} registrar tables: triggers present, no UPDATE/DELETE/TRUNCATE for {who}"))
    if c.execute("SELECT has_schema_privilege(current_user, 'predictor', 'CREATE')").fetchone()[0]:
        out.append(Result("FAIL", "privileges", f"{who} can create in schema predictor"))
    return out
