"""Registrar-Hub role-level custody (registrar-hub.md section 3): separate PostgreSQL roles for the ingest job (filer), the tracking, gate
and relay jobs (tracker) and the read API (reader = registrar_ro). registrar_app holds no right on the Hub base tables, so it cannot read
a `visibility='submitter'` row. Tests first; the matrix below IS the specification of the grants."""
import pytest
from psycopg import errors

from conftest import connect
from registrar import config, hub_settings, plane
from registrar import migrate as M
from registrar.cli import main

import hub_helpers as H

pytestmark = pytest.mark.postgres

BASE = ("idea", "draft", "verdict", "thesis_version", "thesis_event", "outcome", "idea_grade", "rejection", "gate_snapshot", "hub_settings",
        "outbox", "outbox_done")
# role -> table -> privileges it holds (nothing else; and never UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER)
FILER = {t: {"INSERT", "SELECT"} for t in ("idea", "draft", "verdict", "thesis_version", "thesis_event", "rejection", "outbox")} | {"hub_settings": {"SELECT"}}
TRACKER = ({t: {"INSERT", "SELECT"} for t in ("thesis_event", "outcome", "idea_grade", "gate_snapshot", "outbox", "outbox_done")}
           | {t: {"SELECT"} for t in ("idea", "thesis_version", "hub_settings")})
EXPECT = {"registrar_filer": FILER, "registrar_tracker": TRACKER, "registrar_app": {}, "registrar_ro": {}, "predictor_app": {}}
PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@pytest.fixture()
def hub(hub_pg, tmp_path):
    with connect(hub_pg["OWNER"]) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    M.migrate(hub_pg["OWNER"], "hub")
    plane.use("hub")
    return hub_pg, tmp_path / "desk"


def q(dsn, sql, *a):
    with connect(dsn) as c:
        cur = c.execute(sql, a)
        return cur.fetchall() if cur.description else []


def held(dsn, role, table):
    return {p for p in PRIVS if q(dsn, "SELECT has_table_privilege(%s, %s, %s)", role, f"registrar.{table}", p)[0][0]}


@pytest.mark.parametrize("role", sorted(EXPECT))
def test_the_privilege_matrix_on_the_hub_base_tables_is_exactly_the_specification(hub, role):
    d, _ = hub
    got = {t: held(d["OWNER"], role, t) for t in BASE}
    assert {t: p for t, p in got.items() if p} == EXPECT[role]


def test_the_matrix_reaches_the_roles_by_connection_not_only_by_catalog(hub):
    d, _ = hub
    with connect(d["APP"]) as c:                                   # registrar_app can no longer read any submitter base table
        for t in BASE:
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(f"SELECT * FROM registrar.{t}")
    with connect(d["FILER"]) as c:
        for t in ("outcome", "idea_grade", "gate_snapshot", "outbox_done"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(f"SELECT * FROM registrar.{t}")
        c.execute("SELECT count(*) FROM registrar.idea")
    with connect(d["TRACKER"]) as c:
        for t in ("draft", "verdict", "rejection"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(f"SELECT * FROM registrar.{t}")
        c.execute("SELECT count(*) FROM registrar.thesis_version")


def test_the_filer_cannot_write_outcomes_grades_gate_or_the_owners_numbers_and_the_tracker_cannot_file(hub):
    d, _ = hub
    with connect(d["FILER"]) as c:
        for sql in ("INSERT INTO registrar.gate_snapshot (horizon, at, state, report) VALUES ('swing', now(), 'x', '{}')",
                    "INSERT INTO registrar.hub_settings (key, value) VALUES ('max_filing_lag_sessions', '9')"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)
    with connect(d["TRACKER"]) as c:
        for sql in ("INSERT INTO registrar.rejection (bundle_sha256, at, reason) VALUES (repeat('0', 64), now(), 'x')",
                    "INSERT INTO registrar.hub_settings (key, value) VALUES ('max_filing_lag_sessions', '9')"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)


def test_the_v14_tables_keep_the_app_role_and_the_reader_keeps_its_views(hub):
    d, _ = hub
    assert q(d["APP"], "SELECT count(*) FROM registrar.job_runs") == [(0,)]
    assert q(d["APP"], "SELECT count(*) FROM registrar.meta") == [(1,)]
    assert q(d["RO"], "SELECT count(*) FROM registrar.reader_settings") == [(0,)]
    assert q(d["RO"], "SELECT count(*) FROM registrar.public_gate_snapshot") == [(0,)]


def test_the_grants_are_idempotent_and_the_function_is_owner_only(hub):
    d, _ = hub
    q(d["OWNER"], "SELECT registrar.grant_hub_custody()")
    q(d["OWNER"], "SELECT registrar.grant_hub_custody()")
    assert {t: held(d["OWNER"], "registrar_tracker", t) for t in ("outbox",)} == {"outbox": {"INSERT", "SELECT"}}
    with connect(d["APP"]) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute("SELECT registrar.grant_hub_custody()")


def test_migrations_0032_is_hub_only(hub_pg):
    assert 32 in {v for v, _, _ in M.available("hub")} and 32 not in {v for v, _, _ in M.available("registrar")}


# ------------------------------------------------------------------------------------------------ config and CLI
def test_cli_hub_jobs_run_as_their_own_roles_with_the_app_role_blind(hub, monkeypatch, capsys):
    d, desk = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_FILER_DSN", d["FILER"])
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", d["TRACKER"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    monkeypatch.setenv("REGISTRAR_OWNER_DSN", d["OWNER"])
    hub_settings.set_value(d["OWNER"], "max_filing_lag_sessions", "2")
    hub_settings.set_value(d["OWNER"], "calendar_symbol", "SPY")
    H.write(desk, H.make())
    prices = H.FakePrices(H.market())
    from registrar import clock
    with clock.frozen(H.RECEIVED):
        assert main(["--plane", "hub", "ingest", "--desk", str(desk)], source=prices) == 0
    with clock.frozen(H.NOW):
        assert main(["--plane", "hub", "track"], source=prices) == 0
        assert main(["--plane", "hub", "gate-snapshot"]) == 0
    capsys.readouterr()
    assert main(["--plane", "hub", "settings", "show"]) == 0                       # through the reader's view, not the base table
    assert "max_filing_lag_sessions = 2" in capsys.readouterr().out
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.thesis_event WHERE kind = 'tp_hit'") == [(1,)]


# ------------------------------------------------------------------------------------------------ doctor
def test_doctor_verifies_custody_and_fails_when_the_app_role_regains_a_base_table(hub, monkeypatch, capsys):
    d, _ = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    monkeypatch.setenv("REGISTRAR_FILER_DSN", d["FILER"])
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", d["TRACKER"])
    assert main(["--plane", "hub", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "OK   hub custody" in out and "FAIL" not in out
    q(d["OWNER"], "GRANT SELECT ON registrar.idea TO registrar_app")
    assert main(["--plane", "hub", "doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL hub custody" in out and "registrar_app" in out and "idea" in out
    q(d["OWNER"], "REVOKE SELECT ON registrar.idea FROM registrar_app")
    q(d["OWNER"], "GRANT UPDATE ON registrar.outcome TO registrar_tracker")
    assert main(["--plane", "hub", "doctor"]) == 1
    assert "registrar_tracker" in capsys.readouterr().out


def test_doctor_warns_when_the_job_dsns_are_not_set_but_still_checks_custody(hub, monkeypatch, capsys):
    d, _ = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    assert main(["--plane", "hub", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "OK   hub custody" in out and "WARN hub job dsn" in out and "REGISTRAR_FILER_DSN" in out and "REGISTRAR_TRACKER_DSN" in out
