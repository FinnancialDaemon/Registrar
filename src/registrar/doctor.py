"""`registrar doctor`: read-only checks. FAIL = a safety claim or the setup is broken; WARN = attention; OK = verified."""
from dataclasses import dataclass

import psycopg

from . import config, plane, roles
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
        return [Result("FAIL", "config", f"no REGISTRAR_DSN ({roles.name('app')} connection string): env or <home>/secrets/db.env")]
    try:
        with psycopg.connect(app, autocommit=True, connect_timeout=5) as c:
            who = c.execute("SELECT current_user").fetchone()[0]
            out.append(Result("OK", "connect", f"as {who}"))
            have = plane.recorded(c)
            if have is not None and have != plane.current():
                return out + [Result("FAIL", "plane", f"database is plane={have}, this process runs plane={plane.current()}")]
            out.append(Result("OK", "plane", plane.current()))
            out += _checks(c, who)
    except psycopg.Error as e:
        return out + [Result("FAIL", "connect", e.__class__.__name__)]
    if plane.current() == "hub":
        for role, who in (("filer", roles.name("filer")), ("tracker", roles.name("tracker"))):
            if not config.dsn(role):
                out.append(Result("WARN", "hub job dsn", f"no {config.ROLE_VARS[role]} ({who} connection string): the Hub job that needs it will refuse"))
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
    pending = [v for v, _, _ in available(plane.current()) if v not in applied]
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
    if c.execute("SELECT to_regclass('registrar.idea')").fetchone()[0]:
        out.append(check_hub_custody(c))
    if c.execute("SELECT has_schema_privilege(current_user, 'predictor', 'CREATE')").fetchone()[0]:
        out.append(Result("FAIL", "privileges", f"{who} can create in schema predictor"))
    if c.execute("SELECT to_regclass('registrar.filing_releases')").fetchone()[0]:
        out += check_release(c, who)
    if c.execute("SELECT to_regclass('registrar.sim_orders')").fetchone()[0]:
        out += [check_sim_orders(c), check_quote_free(c), check_archive(c), check_lineages(c), check_rules(c), check_verdict_guard(c)]
    return out


HUB_BASE = ("idea", "draft", "verdict", "thesis_version", "thesis_event", "outcome", "idea_grade", "rejection", "gate_snapshot", "hub_settings",
            "outbox", "outbox_done")
HUB_PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
# migration 0032 (registrar-hub.md section 3): exactly these rights on the Hub base tables; every other role (app, reader, predictor) has none
HUB_FILER = {t: {"INSERT", "SELECT"} for t in ("idea", "draft", "verdict", "thesis_version", "thesis_event", "rejection", "outbox")} | {"hub_settings": {"SELECT"}}
HUB_TRACKER = ({t: {"INSERT", "SELECT"} for t in ("thesis_event", "outcome", "idea_grade", "gate_snapshot", "outbox", "outbox_done")}
               | {t: {"SELECT"} for t in ("idea", "thesis_version", "hub_settings")})
HUB_CUSTODY = {"registrar_filer": HUB_FILER, "registrar_tracker": HUB_TRACKER, "registrar_app": {}, "registrar_ro": {}, "predictor_app": {}}   # plain names


def hub_custody(prefix: str | None = None) -> dict:
    """HUB_CUSTODY under the resolved role names (setting role_prefix)."""
    n = roles.names(prefix)
    return {n["filer"]: HUB_FILER, n["tracker"]: HUB_TRACKER, n["app"]: {}, n["ro"]: {}, n["predictor"]: {}}


def check_hub_custody(c) -> Result:
    """Role-level custody of the Hub record: each role holds exactly its rights on the base tables (the reader, the app role and the
    predictor none, so none of them can read a submitter row). A role that does not exist yet is a WARN; any difference is a FAIL."""
    problems, missing = [], []
    for role, want in hub_custody().items():
        if not c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            missing.append(role)
            continue
        for t in HUB_BASE:
            have = {p for p in HUB_PRIVS if c.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"registrar.{t}", p)).fetchone()[0]}
            if have != want.get(t, set()):
                extra, lack = sorted(have - want.get(t, set())), sorted(want.get(t, set()) - have)
                problems.append(f"{role} on {t}:" + (f" extra {','.join(extra)}" if extra else "") + (f" lacks {','.join(lack)}" if lack else ""))
    if problems:
        return Result("FAIL", "hub custody", "; ".join(problems) + " (re-run scripts/create_pg_role.sql, or `SELECT registrar.grant_hub_custody()` as the owner)")
    if missing:
        return Result("WARN", "hub custody", f"role(s) {', '.join(missing)} do not exist: run scripts/create_pg_role.sql")
    return Result("OK", "hub custody", "filer, tracker, app, reader, predictor hold exactly their rights on the Hub base tables; no UPDATE/DELETE/TRUNCATE for any")


RELEASE_ROLE = "registrar_release"                                        # plain default; the role checked is roles.name("release")
RELEASE_ONLY = ("filing_releases", "filing_events")                       # writes that apply a held verdict: the release role alone
RELEASE_MAY_INSERT = {"filing_releases", "filing_events", "counsel_verdicts"}


def check_release(c, who: str) -> list[Result]:
    """The release barrier: the app role cannot insert the release-only tables; the release role exists and holds only what it needs.
    A missing role or DSN is a WARN (not set up yet); a weakened barrier is a FAIL."""
    out: list[Result] = []
    role_name = roles.name("release")
    bad = [t for t in RELEASE_ONLY if c.execute("SELECT has_table_privilege(current_user, %s, 'INSERT')", (f"registrar.{t}",)).fetchone()[0]]
    out.append(Result("FAIL", "release barrier", f"{who} can INSERT into {', '.join(bad)}: the filing path could release a held verdict")
               if bad else Result("OK", "release barrier", f"{who} cannot INSERT into {', '.join(RELEASE_ONLY)}"))
    role = c.execute("SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname = %s",
                     (role_name,)).fetchone()
    if role is None:
        return out + [Result("WARN", "release role", f"role {role_name} does not exist: run scripts/create_pg_role.sql, set REGISTRAR_RELEASE_DSN in {config.release_env_path()}, mode 600 (`gate release` needs it)")]
    problems = ["has a superuser-class attribute"] if role[0] else []
    tables = [r[0] for r in c.execute("SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                      "WHERE n.nspname = 'registrar' AND c.relkind IN ('r','p')")]
    for t in tables:
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            if c.execute("SELECT has_table_privilege(%s, %s, %s)", (role_name, t, priv)).fetchone()[0]:
                problems.append(f"{t}: holds {priv}")
        if t.split(".")[-1] not in RELEASE_MAY_INSERT and c.execute("SELECT has_table_privilege(%s, %s, 'INSERT')", (role_name, t)).fetchone()[0]:
            problems.append(f"{t}: holds INSERT")
    if c.execute("SELECT has_schema_privilege(%s, 'predictor', 'USAGE')", (role_name,)).fetchone()[0]:
        problems.append("can use schema predictor")
    if problems:
        return out + [Result("FAIL", "release role", f"{role_name}: " + "; ".join(problems))]
    if not c.execute("SELECT has_table_privilege(%s, 'registrar.filing_releases', 'INSERT')", (role_name,)).fetchone()[0]:
        return out + [Result("WARN", "release role", f"{role_name} cannot INSERT into filing_releases yet: re-run scripts/create_pg_role.sql (it grants once the schema exists)")]
    try:
        rdsn = config.dsn("release")
    except config.ReleaseConfigError as e:   # a loose file mode weakens the barrier (FAIL); a DSN in the shared db.env is only ignored (WARN)
        return out + [Result("FAIL" if e.weak else "WARN", "release role", str(e))]
    if not rdsn:
        return out + [Result("WARN", "release role", f"{role_name} is set up, but REGISTRAR_RELEASE_DSN is not set (env or {config.release_env_path()}): `gate release` will refuse")]
    return out + [Result("OK", "release role", f"{role_name} holds INSERT only on {', '.join(sorted(RELEASE_MAY_INSERT))}; no UPDATE/DELETE/TRUNCATE; REGISTRAR_RELEASE_DSN set")]


VERDICT_INDEXES = ("counsel_verdicts_one_per_filing", "counsel_verdicts_one_round_per_version")


def check_verdict_guard(c) -> Result:
    """Migration 0023: the trigger that refuses a verdict for a held, unreleased filing is present and enabled, and the two unique indexes
    (one verdict per filing, one round per version) exist and are valid. Without them the release barrier can be walked around."""
    bad = []
    if not c.execute("SELECT 1 FROM pg_trigger WHERE tgrelid = 'registrar.counsel_verdicts'::regclass AND tgname = 'verdict_needs_applied_filing' "
                     "AND NOT tgisinternal AND tgenabled IN ('O', 'A')").fetchone():
        bad.append("trigger verdict_needs_applied_filing missing or disabled")
    for ix in VERDICT_INDEXES:
        if not c.execute("SELECT 1 FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid WHERE i.indrelid = 'registrar.counsel_verdicts'::regclass "
                         "AND x.relname = %s AND i.indisunique AND i.indisvalid", (ix,)).fetchone():
            bad.append(f"unique index {ix} missing")
    return Result("FAIL", "verdict guard", "; ".join(bad) + " (run `registrar migrate`; a missing index with duplicate rows needs a person)") if bad \
        else Result("OK", "verdict guard", "a verdict needs a non-held or released filing of its own thesis; one verdict per filing, one round per version")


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
