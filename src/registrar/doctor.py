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
            "SELECT tgname FROM pg_trigger WHERE tgrelid = %s::regclass AND NOT tgisinternal "
            "AND tgenabled IN ('O', 'A')", (t,))}      # a trigger the owner has DISABLEd does not count
        if not {"no_update_delete", "no_truncate"} <= trig:
            bad.append(f"{t}: missing or disabled trigger")
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            if c.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, priv)).fetchone()[0]:
                bad.append(f"{t}: {who} holds {priv}")
    out.append(Result("FAIL", "append-only", "; ".join(bad)) if bad
               else Result("OK", "append-only", f"{len(tables)} registrar tables: triggers present, no UPDATE/DELETE/TRUNCATE for {who}"))
    if c.execute("SELECT has_schema_privilege(current_user, 'predictor', 'CREATE')").fetchone()[0]:
        out.append(Result("FAIL", "privileges", f"{who} can create in schema predictor"))
    if c.execute("SELECT to_regclass('registrar.sim_orders')").fetchone()[0]:
        out += [check_sim_orders(c), check_quote_free(c), check_archive(c), check_lineages(c), check_rules(c)]
    return out


def check_sim_orders(c) -> Result:
    """Every filed version has exactly one simulated order: the shadow tracker covers every version."""
    n = c.execute("SELECT count(*) FROM registrar.thesis_versions v WHERE (SELECT count(*) FROM registrar.sim_orders s WHERE s.version_id = v.id) <> 1").fetchone()[0]
    total = c.execute("SELECT count(*) FROM registrar.thesis_versions").fetchone()[0]
    return Result("FAIL", "sim orders", f"{n} filed version(s) without exactly one simulated order") if n else Result("OK", "sim orders", f"{total} versions, one simulated order each")


def check_quote_free(c) -> Result:
    n = c.execute("SELECT (SELECT count(*) FROM registrar.thesis_versions WHERE jsonb_path_exists(content_json, '$.evidence[*].quote')) "
                  "+ (SELECT count(*) FROM registrar.filings WHERE jsonb_path_exists(payload, '$.content.evidence[*].quote'))").fetchone()[0]
    return Result("FAIL", "quote-free", f"{n} stored row(s) hold an evidence quote") if n else Result("OK", "quote-free", "no evidence quote in the database")


def check_archive(c) -> Result:
    shas = [r[0] for r in c.execute("SELECT DISTINCT bundle_sha256 FROM registrar.filings WHERE kind IS NOT NULL")]
    d = config.home() / "filings"
    missing = [s for s in shas if not (d / f"{s}.json").is_file()]
    if missing:
        return Result("WARN", "filing archive", f"{len(missing)} of {len(shas)} bundle archive(s) missing from {d} (restored or another home?)")
    return Result("OK", "filing archive", f"{len(shas)} bundle archive(s) present")


def check_lineages(c) -> Result:
    n, counted, pend = c.execute("SELECT count(*), count(*) FILTER (WHERE counted), count(*) FILTER (WHERE NOT counted) FROM registrar.lineage_rep").fetchone()
    held = c.execute("SELECT count(*) FROM registrar.filings f WHERE f.status = 'held' AND NOT EXISTS (SELECT 1 FROM registrar.filing_events e WHERE e.filing_id = f.id)").fetchone()[0]
    unattached = c.execute("SELECT count(*) FROM registrar.lifecycle WHERE lineage_id IS NULL").fetchone()[0]
    detail = f"{n} lineages ({counted} counted, {pend} pending_counsel); {held} held filing(s); {unattached} unattached lifecycle row(s)"
    return Result("WARN" if held else "OK", "lineages", detail)


def check_rules(c) -> Result:
    n = c.execute("SELECT count(*) FROM registrar.rules").fetchone()[0]
    return Result("OK", "rules", f"{n} rules version(s)") if n else Result("WARN", "rules", "no rules: `registrar track` needs `registrar rules add --from FILE`")
