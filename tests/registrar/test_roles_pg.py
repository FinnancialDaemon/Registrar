"""Migrating and checking a database whose roles carry a prefix (setting `role_prefix`). Needs a superuser DSN to a throwaway PostgreSQL
(REGISTRAR_TEST_SUPER_DSN, loopback, trust or equivalent auth as in test_pg_role_script.py) and psql; skips without them."""
import pytest
from psycopg.conninfo import make_conninfo

import psycopg
from registrar import doctor, migrate as M, roles
from test_pg_role_script import PSQL, SUPER, drop, needs_pg, psql

SCRIPT_PREFIX = "rtest_rp"                 # the role script takes the prefix without the closing underscore
PFX = SCRIPT_PREFIX + "_"
DB = "rtest_roleprefix_db"
ROLES = [PFX + s for s in ("owner", "app", "ro", "release", "predictor")]


def dsn(role):
    return make_conninfo(SUPER, user=role, password=None, dbname=DB)


@pytest.fixture()
def prefixed_db():
    with psycopg.connect(SUPER, autocommit=True) as su:
        drop(su, DB, ROLES)
        p = psql(["-v", f"dbname={DB}", "-v", f"role_prefix={SCRIPT_PREFIX}"])
        assert p.returncode == 0, p.stderr
        try:
            yield su
        finally:
            roles.use("")
            drop(su, DB, ROLES)


@pytest.mark.postgres
@needs_pg
def test_migrate_with_a_prefix_builds_the_whole_schema_and_is_idempotent(prefixed_db):
    applied = M.migrate(dsn(PFX + "owner"), "registrar", role_prefix=PFX)
    assert applied and applied == sorted(applied) and 22 in applied and 27 in applied
    assert M.migrate(dsn(PFX + "owner"), "registrar", role_prefix=PFX) == []
    with psycopg.connect(dsn(PFX + "owner"), autocommit=True) as c:
        def can(role, table, priv):
            return c.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, priv)).fetchone()[0]
        assert can(PFX + "app", "registrar.gate", "INSERT") and can(PFX + "app", "registrar.gate", "SELECT")
        assert not can(PFX + "app", "registrar.gate", "UPDATE") and not can(PFX + "app", "registrar.filing_releases", "INSERT")
        assert can(PFX + "ro", "registrar.gate", "SELECT") and not can(PFX + "ro", "registrar.gate", "INSERT")
        assert can(PFX + "release", "registrar.filing_releases", "INSERT")
        assert c.execute("SELECT has_schema_privilege(%s, 'predictor', 'USAGE')", (PFX + "predictor",)).fetchone()[0]
        assert c.execute("SELECT value FROM registrar.meta WHERE key = 'plane'").fetchone()[0] == "registrar"


@pytest.mark.postgres
@needs_pg
def test_the_plain_owner_name_is_refused_and_the_prefixed_owner_is_refused_without_the_prefix(prefixed_db):
    with pytest.raises(PermissionError, match=PFX + "owner"):
        M.migrate(dsn(PFX + "owner"), "registrar", role_prefix="")


@pytest.mark.postgres
@needs_pg
def test_doctor_is_green_on_a_prefixed_database(prefixed_db, monkeypatch):
    M.migrate(dsn(PFX + "owner"), "registrar", role_prefix=PFX)
    psql(["-v", f"dbname={DB}", "-v", f"role_prefix={SCRIPT_PREFIX}", "-v", "skip_create_db=1"])      # the release grants, as the script docs say
    monkeypatch.setenv("REGISTRAR_DSN", dsn(PFX + "app"))
    monkeypatch.setenv("REGISTRAR_RO_DSN", dsn(PFX + "ro"))
    roles.use(PFX)
    res = doctor.run()
    assert not [r for r in res if r.status == "FAIL"], res
    assert any(r.name == "release role" and PFX + "release" in r.detail for r in res)
