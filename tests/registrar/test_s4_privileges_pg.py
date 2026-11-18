"""S4 tables are append-only by privilege AND trigger, proved as registrar_app (and the owner for the trigger)."""
import psycopg
import pytest
from psycopg import errors

from conftest import connect
from registrar import clock
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, dumps, full, seal

pytestmark = pytest.mark.postgres

S4_TABLES = ["filing_events", "rules", "lineages", "thesis_versions", "evidence", "counsel_verdicts", "lifecycle",
             "sim_orders", "plan_refs", "tracking", "outcomes", "filings"]
VIEWS = ["lineage_rep", "current_tracking", "current_outcomes", "counted_outcomes", "verdict_timing"]


@pytest.fixture(scope="module")
def seeded(pg, tmp_path_factory):
    """Every S4 table gets at least one row (a row trigger cannot fire on an empty table): a held-then-applied verdict
    (filing_events), rules, a tracked and labelled market (plan_refs, tracking, outcomes)."""
    import uuid
    from datetime import datetime, timezone

    from registrar import rules, track
    from s4_helpers import FakePrices, market, row

    home = tmp_path_factory.mktemp("home")
    from s4_helpers import add_rules
    add_rules(pg["APP"])      # S6: provenance rule stated explicitly (off)
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(3), row(4)], inst)), home=home)
        ingest(pg["APP"], dumps(seal(full()["pending"], inst)), home=home)
    from registrar import gate
    gate.release(pg["RELEASE"], inst, 3, "tester", "test release: a held verdict is applied only by a human")   # -> filing_events, filing_releases
    add_rules(pg["APP"])
    asof = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
    track.run_track(pg["APP"], FakePrices(market()), now=asof)
    track.run_label(pg["APP"], now=asof)
    return inst


@pytest.mark.parametrize("table", S4_TABLES)
def test_app_has_no_update_delete_truncate_privilege(pg, table):
    with connect(pg["APP"]) as c:
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            assert not c.execute("SELECT has_table_privilege(current_user, %s, %s)", (f"registrar.{table}", priv)).fetchone()[0]
        for priv in ("INSERT", "SELECT") if table != "filing_events" else ("SELECT",):   # filing_events: INSERT is registrar_release's alone (0022)
            assert c.execute("SELECT has_table_privilege(current_user, %s, %s)", (f"registrar.{table}", priv)).fetchone()[0]


@pytest.mark.parametrize("table", S4_TABLES)
def test_app_statements_refused(pg, seeded, table):
    with connect(pg["APP"]) as c:
        for sql in (f"UPDATE registrar.{table} SET ingest_time = now()", f"DELETE FROM registrar.{table}", f"TRUNCATE registrar.{table} CASCADE"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)


@pytest.mark.parametrize("table", S4_TABLES)
def test_triggers_refuse_even_the_owner(pg, seeded, table):
    """Privilege revoked AND trigger: the owner (who holds the privilege) is still stopped."""
    with connect(pg["OWNER"]) as c:
        for sql in (f"UPDATE registrar.{table} SET ingest_time = now()", f"DELETE FROM registrar.{table}"):
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                c.execute(sql)
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            c.execute(f"TRUNCATE registrar.{table} CASCADE")


@pytest.mark.parametrize("view", VIEWS)
def test_views_are_read_only_for_app(pg, view):
    with connect(pg["APP"]) as c:
        assert c.execute("SELECT has_table_privilege(current_user, %s, 'SELECT')", (f"registrar.{view}",)).fetchone()[0]
        for priv in ("INSERT", "UPDATE", "DELETE"):
            assert not c.execute("SELECT has_table_privilege(current_user, %s, %s)", (f"registrar.{view}", priv)).fetchone()[0]


def test_ro_and_predictor_roles_cannot_write(pg):
    for role in ("RO", "PREDICTOR"):
        with connect(pg[role]) as c:
            for t in S4_TABLES:
                assert not c.execute("SELECT has_table_privilege(current_user, %s, 'INSERT')", (f"registrar.{t}",)).fetchone()[0]


def test_ingest_time_cannot_be_backdated_on_new_tables(pg, seeded):
    with connect(pg["APP"]) as c:
        row = c.execute("INSERT INTO registrar.rules (params, ingest_time) VALUES ('{}', '2001-01-01') RETURNING ingest_time").fetchone()
        assert row[0].year >= 2026


def test_database_refuses_quotes_and_analysis_requests_directly(pg, seeded):
    with connect(pg["APP"]) as c:
        with pytest.raises(errors.CheckViolation):
            c.execute("INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, payload) VALUES ('q', 1, %s, "
                      "'{\"content\":{\"evidence\":[{\"quote\":\"outside text\"}]}}')", ("ab" * 32,))
