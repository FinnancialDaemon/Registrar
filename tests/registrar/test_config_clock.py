from datetime import datetime, timedelta, timezone

import pytest

from registrar import clock, config


@pytest.mark.unit
def test_home_default_and_env(monkeypatch, tmp_path):
    assert config.home() == tmp_path / "registrar_home"
    monkeypatch.delenv("REGISTRAR_HOME")
    assert config.home().name == ".registrar"


@pytest.mark.unit
def test_dsn_from_env_and_secrets_file(monkeypatch, temp_home):
    assert config.dsn("app") is None
    monkeypatch.setenv("REGISTRAR_DSN", "postgresql://a@h/d")
    assert config.dsn("app") == "postgresql://a@h/d"
    monkeypatch.delenv("REGISTRAR_DSN")
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("# c\nREGISTRAR_OWNER_DSN=postgresql://o@h/d\n")
    assert config.dsn("owner") == "postgresql://o@h/d"
    assert config.dsn("ro") is None


@pytest.mark.unit
def test_dsn_unknown_role():
    with pytest.raises(ValueError):
        config.dsn("root")


@pytest.mark.unit
def test_clock_is_utc_aware_and_freezable():
    now = clock.now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    with clock.frozen(fixed):
        assert clock.now() == fixed
    assert clock.now() != fixed
