"""The release barrier is in the DATABASE: only the registrar_release role can insert into filing_releases (and so apply a held
verdict); registrar_app cannot, so the filing path cannot release even with a code bug. `gate release` uses REGISTRAR_RELEASE_DSN."""
import uuid

import psycopg
import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, config, doctor, gate
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, dumps, row, seal


# ------------------------------------------------------------------------------------------------ no database needed
@pytest.mark.unit
def test_release_dsn_is_a_configured_role(temp_home, monkeypatch):
    assert config.ROLE_VARS["release"] == "REGISTRAR_RELEASE_DSN" and config.dsn("release") is None
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("REGISTRAR_RELEASE_DSN=postgresql://x@h/d\n")
    assert config.dsn("release") == "postgresql://x@h/d"


@pytest.mark.unit
def test_cli_release_refuses_clearly_without_the_release_dsn(temp_home, monkeypatch, capsys):
    from registrar import cli
    monkeypatch.setenv("REGISTRAR_DSN", "postgresql://registrar_app@127.0.0.1/none")   # the app DSN must NOT be used as a fallback
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    called = []
    monkeypatch.setattr(gate, "release", lambda *a, **k: called.append(a))
    assert main(["gate", "release", "--instance", "an-x", "--filing", "3", "--by", "Ana", "--reason", "why"]) == 1
    assert "REGISTRAR_RELEASE_DSN" in capsys.readouterr().out and not called


# ------------------------------------------------------------------------------------------------ privileges
pg_mark = pytest.mark.postgres


@pg_mark
def test_app_cannot_insert_into_filing_releases_or_filing_events(pg):
    with connect(pg["APP"]) as c:
        for t in ("filing_releases", "filing_events"):
            assert not c.execute("SELECT has_table_privilege(current_user, %s, 'INSERT')", (f"registrar.{t}",)).fetchone()[0]
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.filing_releases (filing_id, released_by, reason) VALUES (1,'a','b')")
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.filing_events (filing_id, at, status, reason) VALUES (1, now(), 'applied', 'x')")


@pg_mark
def test_release_role_has_only_what_a_release_needs(pg):
    with connect(pg["RELEASE"]) as c:
        assert c.execute("SELECT current_user").fetchone()[0] == "registrar_release"
        assert c.execute("SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()[0] is False
        for t in ("filing_releases", "filing_events", "counsel_verdicts"):
            assert c.execute("SELECT has_table_privilege(current_user, %s, 'INSERT')", (f"registrar.{t}",)).fetchone()[0], t
        # nothing else: no insert elsewhere, no update/delete/truncate anywhere, no predictor schema
        tables = [r[0] for r in c.execute("SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                          "WHERE n.nspname = 'registrar' AND c.relkind IN ('r','p')")]
        for t in tables:
            for priv in ("UPDATE", "DELETE", "TRUNCATE"):
                assert not c.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, priv)).fetchone()[0], (t, priv)
            if t.split(".")[-1] not in ("filing_releases", "filing_events", "counsel_verdicts"):
                assert not c.execute("SELECT has_table_privilege(current_user, %s, 'INSERT')", (t,)).fetchone()[0], t
        assert not c.execute("SELECT has_schema_privilege(current_user, 'predictor', 'USAGE')").fetchone()[0]
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.filings (instance_id, outbox_id, kind, status) VALUES ('x',1,'k','s')")


@pg_mark
def test_ro_and_predictor_cannot_insert_into_filing_releases(pg):
    for k in ("RO", "PREDICTOR"):
        with connect(pg[k]) as c:
            assert not c.execute("SELECT has_table_privilege(current_user, 'registrar.filing_releases', 'INSERT')").fetchone()[0]


@pg_mark
def test_release_works_with_the_release_role_and_not_with_the_app_role(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(3)], inst)), home=temp_home)                              # held
        ingest(pg["APP"], dumps(seal([row(i) for i in range(1, 16)], inst)), home=temp_home)       # its freeze arrives
    with pytest.raises(errors.InsufficientPrivilege):
        gate.release(pg["APP"], inst, 3, "Ana", "tries as the app role")
    with connect(pg["RO"]) as c:
        assert c.execute("SELECT count(*) FROM registrar.filing_releases r JOIN registrar.filings f ON f.id = r.filing_id WHERE f.instance_id = %s", (inst,)).fetchone()[0] == 0
    assert gate.release(pg["RELEASE"], inst, 3, "Ana", "reviewed by hand") > 0


@pg_mark
def test_cli_release_uses_the_release_dsn(pg, temp_home, monkeypatch, capsys):
    from registrar import cli
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(3)], inst)), home=temp_home)
        ingest(pg["APP"], dumps(seal([row(i) for i in range(1, 16)], inst)), home=temp_home)
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    args = ["gate", "release", "--instance", inst, "--filing", "3", "--by", "Ana", "--reason", "why"]
    assert main(args) == 1 and "REGISTRAR_RELEASE_DSN" in capsys.readouterr().out
    monkeypatch.setenv("REGISTRAR_RELEASE_DSN", pg["RELEASE"])
    assert main(args) == 0


# ------------------------------------------------------------------------------------------------ doctor
@pg_mark
def test_doctor_ok_with_the_release_role(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setenv("REGISTRAR_RELEASE_DSN", pg["RELEASE"])
    res = {r.name: r for r in doctor.run()}
    assert res["release barrier"].status == "OK" and res["release role"].status == "OK"
    assert not any(r.status == "FAIL" for r in res.values())


@pg_mark
def test_doctor_warns_not_fails_when_the_release_dsn_is_not_set(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    res = {r.name: r for r in doctor.run()}
    assert res["release barrier"].status == "OK"
    assert res["release role"].status == "WARN" and "REGISTRAR_RELEASE_DSN" in res["release role"].detail


@pg_mark
def test_doctor_fails_if_app_could_insert_into_filing_releases(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        o.execute("GRANT INSERT ON registrar.filing_releases TO registrar_app")
        try:
            res = {r.name: r for r in doctor.run()}
        finally:
            o.execute("REVOKE INSERT ON registrar.filing_releases FROM registrar_app")
    assert res["release barrier"].status == "FAIL"


@pg_mark
def test_doctor_fails_if_the_release_role_holds_update(pg, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setenv("REGISTRAR_RELEASE_DSN", pg["RELEASE"])
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        o.execute("GRANT UPDATE ON registrar.filings TO registrar_release")
        try:
            res = {r.name: r for r in doctor.run()}
        finally:
            o.execute("REVOKE UPDATE ON registrar.filings FROM registrar_release")
    assert res["release role"].status == "FAIL"
