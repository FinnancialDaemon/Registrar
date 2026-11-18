"""The safety claim: append-only by privilege AND by trigger, proved as registrar_app. Real Postgres required."""
import uuid

import psycopg
import pytest
from psycopg import errors

from conftest import connect

pytestmark = pytest.mark.postgres


def new_filing(app, **over):
    row = dict(instance_id="inst-" + uuid.uuid4().hex[:8], outbox_id=1, bundle_sha256="ab" * 32, payload="{}")
    row.update(over)
    return app.execute(
        "INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, payload) "
        "VALUES (%(instance_id)s, %(outbox_id)s, %(bundle_sha256)s, %(payload)s::jsonb) RETURNING id, ingest_time",
        row).fetchone()


def test_schemas_and_tables_exist(pg):
    with connect(pg["RO"]) as c:
        names = {r[0] for r in c.execute("SELECT schema_name FROM information_schema.schemata")}
        assert {"registrar", "predictor"} <= names
        tabs = {tuple(r) for r in c.execute(
            "SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema IN ('registrar','predictor')")}
        assert {("registrar", "filings"), ("registrar", "job_runs"), ("registrar", "schema_migrations"),
                ("predictor", "runs"), ("predictor", "job_runs")} <= tabs


def test_app_can_insert_and_select(pg):
    with connect(pg["APP"]) as app:
        fid, _ = new_filing(app)
        assert app.execute("SELECT count(*) FROM registrar.filings WHERE id=%s", (fid,)).fetchone()[0] == 1


def test_ingest_time_is_server_set_and_cannot_be_backdated(pg):
    with connect(pg["APP"]) as app:
        row = app.execute(
            "INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, payload, ingest_time) "
            "VALUES (%s, 1, %s, '{}', '2001-01-01T00:00:00Z') RETURNING ingest_time, now()",
            ("inst-" + uuid.uuid4().hex[:8], "cd" * 32)).fetchone()
        assert row[0].year >= 2026
        assert row[0].tzinfo is not None


def test_ingest_time_default_advances_inside_one_transaction(pg):
    with connect(pg["APP"]) as app, app.transaction():
        a = new_filing(app)[1]
        b = new_filing(app)[1]
        assert b > a  # clock_timestamp(), not now()


def test_unique_source_key(pg):
    with connect(pg["APP"]) as app:
        new_filing(app, instance_id="dup-" + uuid.uuid4().hex[:6])
        iid = "dup-" + uuid.uuid4().hex[:6]
        new_filing(app, instance_id=iid)
        with pytest.raises(errors.UniqueViolation):
            new_filing(app, instance_id=iid)


@pytest.mark.parametrize("sql", [
    "UPDATE registrar.filings SET payload='{}' WHERE id=%s",
    "DELETE FROM registrar.filings WHERE id=%s",
])
def test_app_update_delete_refused_by_privilege(pg, sql):
    with connect(pg["APP"]) as app:
        fid, _ = new_filing(app)
        with pytest.raises(errors.InsufficientPrivilege):
            app.execute(sql, (fid,))


def test_app_truncate_refused_by_privilege(pg):
    with connect(pg["APP"]) as app, pytest.raises(errors.InsufficientPrivilege):
        app.execute("TRUNCATE registrar.filings")


@pytest.mark.parametrize("sql", [
    "UPDATE registrar.filings SET payload='{\"x\":1}' WHERE id=%s",
    "DELETE FROM registrar.filings WHERE id=%s",
])
def test_triggers_block_even_the_owner(pg, sql):
    """Second layer: the owner holds every privilege, so only the trigger stops it."""
    with connect(pg["APP"]) as app:
        fid, _ = new_filing(app)
    with connect(pg["OWNER"]) as owner, pytest.raises(errors.RaiseException, match="append-only"):
        owner.execute(sql, (fid,))


def test_truncate_trigger_blocks_the_owner(pg):
    with connect(pg["OWNER"]) as owner, pytest.raises(errors.RaiseException, match="append-only"):
        owner.execute("TRUNCATE registrar.filings CASCADE")


def test_job_runs_append_only_too(pg):
    with connect(pg["APP"]) as app:
        jid = app.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status) "
                          "VALUES ('t', now(), now(), 'ok') RETURNING id").fetchone()[0]
        with pytest.raises(errors.InsufficientPrivilege):
            app.execute("UPDATE registrar.job_runs SET status='fail' WHERE id=%s", (jid,))
    with connect(pg["OWNER"]) as owner, pytest.raises(errors.RaiseException):
        owner.execute("DELETE FROM registrar.job_runs WHERE id=%s", (jid,))


def test_job_runs_status_checked(pg):
    with connect(pg["APP"]) as app, pytest.raises(errors.CheckViolation):
        app.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status) "
                    "VALUES ('t', now(), now(), 'weird')")


def test_ro_selects_both_schemas_and_writes_nothing(pg):
    with connect(pg["RO"]) as ro:
        ro.execute("SELECT count(*) FROM registrar.filings")
        ro.execute("SELECT count(*) FROM predictor.runs")
        with pytest.raises(errors.InsufficientPrivilege):
            ro.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status) VALUES ('t',now(),now(),'ok')")
        with pytest.raises(errors.InsufficientPrivilege):
            ro.execute("INSERT INTO predictor.runs (kind) VALUES ('x')")


def test_predictor_app_full_on_predictor_none_on_registrar(pg):
    with connect(pg["PREDICTOR"]) as p:
        rid = p.execute("INSERT INTO predictor.runs (kind) VALUES ('replay') RETURNING id").fetchone()[0]
        p.execute("UPDATE predictor.runs SET kind='replay2' WHERE id=%s", (rid,))
        p.execute("DELETE FROM predictor.runs WHERE id=%s", (rid,))
        p.execute("INSERT INTO predictor.job_runs (job, started_at, finished_at, status) VALUES ('t',now(),now(),'ok')")
        p.execute("SELECT count(*) FROM registrar.filings")
        for sql in ("INSERT INTO registrar.job_runs (job, started_at, finished_at, status) VALUES ('t',now(),now(),'ok')",
                    "UPDATE registrar.filings SET payload='{}'", "DELETE FROM registrar.filings",
                    "TRUNCATE registrar.filings"):
            with pytest.raises(errors.InsufficientPrivilege):
                p.execute(sql)


def test_app_cannot_write_predictor_or_create_objects(pg):
    with connect(pg["APP"]) as app:
        with pytest.raises(errors.InsufficientPrivilege):
            app.execute("INSERT INTO predictor.runs (kind) VALUES ('x')")
        for sql in ("CREATE TABLE registrar.evil (x int)", "CREATE TABLE public.evil (x int)",
                    "DROP TABLE registrar.filings"):
            with pytest.raises((errors.InsufficientPrivilege, errors.UndefinedTable)):
                app.execute(sql)


def test_migrations_idempotent(pg):
    from registrar.migrate import migrate

    with connect(pg["OWNER"]) as c:
        before = c.execute("SELECT version FROM registrar.schema_migrations ORDER BY version").fetchall()
    assert migrate(pg["OWNER"]) == []  # nothing left to apply
    assert migrate(pg["OWNER"]) == []
    with connect(pg["OWNER"]) as c:
        assert c.execute("SELECT version FROM registrar.schema_migrations ORDER BY version").fetchall() == before
    assert before


def test_migrate_refuses_non_owner(pg):
    from registrar.migrate import migrate

    with pytest.raises(Exception):
        migrate(pg["APP"])
