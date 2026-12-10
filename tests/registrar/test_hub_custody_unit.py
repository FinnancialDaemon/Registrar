"""Hub custody, no database: the job DSN variables and the refusal to fall back to registrar_app."""
import pytest

from registrar import config
from registrar.cli import main

import hub_helpers as H


@pytest.mark.unit
def test_filer_and_tracker_dsns_come_from_their_own_variables(monkeypatch):
    monkeypatch.setenv("REGISTRAR_FILER_DSN", "postgresql://f@h/db")
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", "postgresql://t@h/db")
    assert config.dsn("filer") == "postgresql://f@h/db" and config.dsn("tracker") == "postgresql://t@h/db"
    assert config.ROLE_VARS["filer"] == "REGISTRAR_FILER_DSN" and config.ROLE_VARS["tracker"] == "REGISTRAR_TRACKER_DSN"


@pytest.mark.unit
@pytest.mark.parametrize("argv, var", [(["ingest"], "REGISTRAR_FILER_DSN"), (["track"], "REGISTRAR_TRACKER_DSN"),
                                       (["gate-snapshot"], "REGISTRAR_TRACKER_DSN"), (["relay", "--once"], "REGISTRAR_TRACKER_DSN")])
def test_hub_jobs_name_their_own_role_dsn_and_never_fall_back_to_the_app_role(monkeypatch, capsys, argv, var):
    monkeypatch.setenv("REGISTRAR_DSN", "postgresql://registrar_app@127.0.0.1:1/none")
    monkeypatch.setenv("EVENTHUB_URL", "http://127.0.0.1:1/v1")
    assert main(["--plane", "hub", *argv], source=H.FakePrices({})) == 1
    assert var in capsys.readouterr().out
