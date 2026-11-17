import pytest

from conftest import TEST_DSNS
from registrar import doctor
from registrar.cli import main


@pytest.mark.unit
def test_doctor_fails_without_dsn(capsys):
    assert main(["doctor"]) == 1
    assert "REGISTRAR_DSN" in capsys.readouterr().out


@pytest.mark.unit
def test_unknown_command_is_usage_error(capsys):
    assert main(["nope"]) == 2


@pytest.mark.unit
def test_migrate_needs_owner_dsn(capsys):
    assert main(["migrate"]) == 1
    assert "REGISTRAR_OWNER_DSN" in capsys.readouterr().out


@pytest.mark.postgres
def test_doctor_all_ok_on_test_db(pg, monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["RO"])
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out and "append-only" in out


@pytest.mark.postgres
def test_doctor_fails_if_app_has_update(pg, monkeypatch):
    """Doctor must detect a weakened privilege, not just report green."""
    import psycopg

    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    with psycopg.connect(pg["OWNER"], autocommit=True) as o:
        o.execute("GRANT UPDATE ON registrar.filings TO registrar_app")
        try:
            results = doctor.run()
        finally:
            o.execute("REVOKE UPDATE ON registrar.filings FROM registrar_app")
    assert any(r.status == "FAIL" for r in results)


@pytest.mark.postgres
def test_main_migrate_as_owner(pg, monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_OWNER_DSN", pg["OWNER"])
    assert main(["migrate"]) == 0
