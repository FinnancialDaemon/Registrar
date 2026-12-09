"""scripts/create_pg_role.sql: plain mode (seven roles, as before) and prefixed mode (-v role_prefix=NAME: five roles, no filer/tracker,
same rights per role). The text tests always run; the psql tests need a superuser DSN (REGISTRAR_TEST_SUPER_DSN, database `postgres`
of the throwaway PostgreSQL, loopback) and psql, and skip without them."""
import glob
import os
import re
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "create_pg_role.sql"
SUPER = os.environ.get("REGISTRAR_TEST_SUPER_DSN", "").strip()
PSQL = shutil.which("psql") or next(iter(sorted(glob.glob("/opt/homebrew/opt/postgresql@*/bin/psql"))), None)
PLAIN = ["registrar_owner", "registrar_app", "registrar_ro", "predictor_app", "registrar_release", "registrar_filer", "registrar_tracker"]
PREFIX = "rtest_pers"
PREFIXED = [f"{PREFIX}_owner", f"{PREFIX}_app", f"{PREFIX}_ro", f"{PREFIX}_predictor", f"{PREFIX}_release"]
# prefixed role -> the plain role with the same job
TWIN = dict(zip(PREFIXED, ["registrar_owner", "registrar_app", "registrar_ro", "predictor_app", "registrar_release"]))


@pytest.mark.unit
def test_the_prefixed_next_line_points_to_the_role_prefix_setting():
    t = SCRIPT.read_text()
    assert "NOT usable yet" not in t and "REGISTRAR_ROLE_PREFIX" in t and "--role-prefix" in t


@pytest.mark.unit
def test_the_prefixed_hint_has_no_space_inside_the_prefix():
    # psql's \echo joins its arguments with a space, so ":role_prefix '_'" would print "registrar_personal _"
    t = SCRIPT.read_text()
    assert not re.search(r"\\echo[^\n]*:role_prefix\s+'_", t)
    assert not re.search(r"\\echo[^\n]*'\s+:role_prefix\s+'", t)


@pytest.mark.unit
def test_script_text_names_both_modes_and_the_personal_files():
    t = SCRIPT.read_text()
    assert "role_prefix" in t and "registrar_personal" in t
    assert "~/FinnDaemon/var/registrar/secrets/db.env" in t and "release.env" in t
    assert "REGISTRAR_RELEASE_DSN" in t
    for r in PLAIN:                       # plain mode still names all seven
        assert r in t


def psql(args, dbname="postgres"):
    dsn = make_conninfo(SUPER, dbname=dbname)
    return subprocess.run([PSQL, "-X", "-q", "-v", "ON_ERROR_STOP=1", *args, "-f", str(SCRIPT), dsn], capture_output=True, text=True, timeout=60)


needs_pg = pytest.mark.skipif(not SUPER or not PSQL, reason="set REGISTRAR_TEST_SUPER_DSN (superuser, loopback, throwaway PostgreSQL) and have psql")


@pytest.fixture()
def su():
    with psycopg.connect(SUPER, autocommit=True) as c:
        yield c


def attrs(su, names):
    return {r[0]: r[1:] for r in su.execute(
        "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolcanlogin, rolconnlimit FROM pg_roles "
        "WHERE rolname = ANY(%s)", (names,)).fetchall()}


def drop(su, dbname, roles):
    su.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
    for r in roles:
        if su.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (r,)).fetchone():
            su.execute(f'DROP OWNED BY "{r}"')
            su.execute(f'DROP ROLE "{r}"')


@pytest.mark.postgres
@needs_pg
def test_plain_mode_makes_the_seven_plain_roles(su):
    db = "rtest_plain_db"
    try:
        p = psql(["-v", f"dbname={db}"])
        assert p.returncode == 0, p.stderr
        assert "seven roles" in p.stdout and "<home>/secrets/db.env" in p.stdout
        a = attrs(su, PLAIN)
        assert sorted(a) == sorted(PLAIN)
        assert all(v == (False, False, False, False, False, True, 20) for v in a.values())
        assert su.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (db,)).fetchone()[0] == "registrar_owner"
        assert su.execute("SELECT has_database_privilege('registrar_filer', %s, 'CONNECT')", (db,)).fetchone()[0] is True
    finally:
        su.execute(f'DROP DATABASE IF EXISTS "{db}"')


@pytest.mark.postgres
@needs_pg
def test_prefixed_mode_makes_five_roles_and_no_filer_or_tracker(su):
    db = "rtest_pers_db"
    try:
        p = psql(["-v", f"dbname={db}", "-v", f"role_prefix={PREFIX}", "-v", "connlimit=7"])
        assert p.returncode == 0, p.stderr
        assert "five roles" in p.stdout and "~/FinnDaemon/var/registrar/secrets/db.env" in p.stdout and "release.env" in p.stdout
        a = attrs(su, PREFIXED)
        assert sorted(a) == sorted(PREFIXED)
        assert all(v == (False, False, False, False, False, True, 7) for v in a.values())
        assert not su.execute("SELECT 1 FROM pg_roles WHERE rolname LIKE %s AND (rolname LIKE '%%filer%%' OR rolname LIKE '%%tracker%%')",
                              (PREFIX + "%",)).fetchone()
        assert su.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (db,)).fetchone()[0] == f"{PREFIX}_owner"
        for r in PREFIXED:
            assert su.execute("SELECT has_database_privilege(%s, %s, 'CONNECT')", (r, db)).fetchone()[0] is True
        assert su.execute("SELECT has_database_privilege('registrar_app', %s, 'CONNECT')", (db,)).fetchone()[0] is False   # PUBLIC revoked
        # idempotent
        assert psql(["-v", f"dbname={db}", "-v", f"role_prefix={PREFIX}", "-v", "skip_create_db=1"]).returncode == 0
    finally:
        drop(su, db, PREFIXED)


@pytest.mark.postgres
@needs_pg
@pytest.mark.parametrize("bad", ["Bad", "1abc", "a-b", "x" * 41, "", "registrar", "predictor"])
def test_a_bad_prefix_is_refused_with_a_nonzero_exit_and_creates_nothing(su, bad):
    p = psql(["-v", "dbname=rtest_bad_db", "-v", f"role_prefix={bad}"])
    assert p.returncode != 0 and "role_prefix" in p.stdout + p.stderr
    assert not su.execute("SELECT 1 FROM pg_database WHERE datname='rtest_bad_db'").fetchone()


@pytest.mark.postgres
@needs_pg
def test_prefixed_roles_get_the_same_rights_as_their_plain_twins_on_a_migrated_schema(su):
    """The release role's grants are made by the script once the schema exists: the prefixed release role must end with exactly the
    privileges of registrar_release; the others hold only CONNECT here (their table grants come from the migrations)."""
    from registrar.migrate import migrate
    db = "rtest_rights_db"
    try:
        assert psql(["-v", f"dbname={db}"]).returncode == 0
        migrate(make_conninfo(SUPER, user="registrar_owner", password=None, dbname=db))     # whatever the superuser is called
        p = psql(["-v", f"dbname={db}", "-v", f"role_prefix={PREFIX}", "-v", "skip_create_db=1"])
        assert p.returncode == 0, p.stderr
        with psycopg.connect(make_conninfo(SUPER, dbname=db), autocommit=True) as c:
            def privs(role):
                return sorted(c.execute(
                    "SELECT c.relname, p FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace, "
                    "unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p WHERE n.nspname IN ('registrar','predictor') AND c.relkind IN ('r','v') "
                    "AND has_table_privilege(%s, c.oid, p)", (role,)).fetchall())
            assert privs(f"{PREFIX}_release") == privs("registrar_release") and privs("registrar_release")
            assert c.execute("SELECT has_schema_privilege(%s,'registrar','USAGE')", (f"{PREFIX}_release",)).fetchone()[0] is True
            for r in PREFIXED:
                if r != f"{PREFIX}_release":
                    assert privs(r) == [], r                    # nothing beyond CONNECT until a migration names them
    finally:
        drop(su, db, PREFIXED)
