"""Role-name awareness (setting `role_prefix`): resolution, validation, SQL rendering, and the code that names roles. No database."""
import contextlib
import re
from importlib import resources

import pytest

from registrar import config, doctor, migrate as M, roles, track_record, weekly
from registrar.cli import main

PLAIN_NAMES = ("registrar_owner", "registrar_app", "registrar_ro", "predictor_app", "registrar_release", "registrar_filer", "registrar_tracker")
PFX = "registrar_personal_"


@pytest.fixture(autouse=True)
def reset_roles(monkeypatch):
    monkeypatch.delenv("REGISTRAR_ROLE_PREFIX", raising=False)
    roles.use("")
    yield
    roles.use("")


def _all_migrations() -> dict[str, str]:
    return {f.name: f.read_text() for f in resources.files("registrar").joinpath("migrations").iterdir() if f.name.endswith(".sql")}


# ------------------------------------------------------------------------------------------------ validation and names
@pytest.mark.unit
@pytest.mark.parametrize("ok", ["", "registrar_personal_", "x_", "a1_b2_", "p" * 40 + "_"])
def test_valid_prefixes(ok):
    assert roles.validate(ok) == ok


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["pg_", "pg_x_", "pg_personal_", "pg_1_"])
def test_pg_prefix_is_reserved_by_postgres(bad):
    with pytest.raises(ValueError, match="pg_.*reserved"):
        roles.validate(bad)
    with pytest.raises(ValueError, match="pg_"):
        roles.names(bad)


@pytest.mark.unit
def test_only_a_pg_start_is_reserved():
    assert roles.validate("pgx_") == "pgx_"
    assert roles.validate("registrar_personal_") == "registrar_personal_"


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["registrar_personal", "Registrar_", "1abc_", "_x_", "a-b_", "a b_", "a;drop_", "p" * 41 + "_", "_",
                                 "registrar_", "predictor_", "registrar_personal_\n"])
def test_invalid_prefixes_refused(bad):
    with pytest.raises(ValueError):
        roles.validate(bad)


@pytest.mark.unit
def test_plain_names_are_todays_names():
    assert roles.names("") == {"owner": "registrar_owner", "app": "registrar_app", "ro": "registrar_ro", "predictor": "predictor_app",
                               "release": "registrar_release", "filer": "registrar_filer", "tracker": "registrar_tracker"}
    assert tuple(roles.names("").values()) == PLAIN_NAMES


@pytest.mark.unit
def test_prefixed_names_match_the_role_script():
    n = roles.names(PFX)
    assert (n["owner"], n["app"], n["ro"], n["release"], n["predictor"]) == tuple(PFX + s for s in ("owner", "app", "ro", "release", "predictor"))
    assert not set(n.values()) & set(PLAIN_NAMES)
    assert all(len(v) <= 63 for v in roles.names("p" * 40 + "_").values())


@pytest.mark.unit
def test_current_defaults_empty_and_use_validates():
    assert roles.current() == "" and roles.name("ro") == "registrar_ro"
    roles.use(PFX)
    assert roles.name("ro") == PFX + "ro" and roles.name("owner") == PFX + "owner"
    with pytest.raises(ValueError):
        roles.use("Bad")
    with pytest.raises(ValueError):
        roles.name("nobody")


# ------------------------------------------------------------------------------------------------ resolution: flag, env, db.env
@pytest.mark.unit
def test_resolution_order(temp_home, monkeypatch):
    assert roles.resolve(None) == ""
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("REGISTRAR_ROLE_PREFIX=from_file_\n")
    assert roles.resolve(None) == "from_file_"
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "from_env_")
    assert roles.resolve(None) == "from_env_"
    assert roles.resolve("from_flag_") == "from_flag_"
    assert roles.resolve("") == ""                   # an empty flag is given: it forces the plain names, over env and file


@pytest.mark.unit
def test_empty_flag_forces_plain_names_over_env_and_file(temp_home, monkeypatch):
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("REGISTRAR_ROLE_PREFIX=from_file_\n")
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "from_env_")
    assert roles.resolve("") == ""
    assert roles.resolve("   ") == ""                # stripped first, so whitespace is an empty flag too


@pytest.mark.unit
def test_present_env_wins_over_file_even_when_empty(temp_home, monkeypatch):
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("REGISTRAR_ROLE_PREFIX=from_file_\n")
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "")
    assert roles.resolve(None) == ""                 # an exported empty variable is a setting: plain names, file ignored
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "   ")
    assert roles.resolve(None) == ""


@pytest.mark.unit
def test_values_are_stripped_from_flag_env_and_file(temp_home, monkeypatch):
    (temp_home / "secrets").mkdir()
    (temp_home / "secrets" / "db.env").write_text("REGISTRAR_ROLE_PREFIX=  from_file_  \n")
    monkeypatch.delenv("REGISTRAR_ROLE_PREFIX", raising=False)
    assert roles.resolve(None) == "from_file_"
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "  from_env_\t")
    assert roles.resolve(None) == "from_env_"
    assert roles.resolve("  from_flag_ ") == "from_flag_"


@pytest.mark.unit
def test_resolution_refuses_invalid(monkeypatch):
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", "NoUnderscore")
    with pytest.raises(ValueError):
        roles.resolve(None)


# ------------------------------------------------------------------------------------------------ SQL rendering
@pytest.mark.unit
def test_plain_rendering_is_identity_for_every_migration():
    for name, sql in _all_migrations().items():
        assert roles.render(sql, "") == sql, name


@pytest.mark.unit
def test_prefixed_rendering_leaves_no_plain_role_name():
    named = 0
    for name, sql in _all_migrations().items():
        out = roles.render(sql, PFX)
        for plain in PLAIN_NAMES:
            assert not re.search(rf"(?<![A-Za-z0-9_]){plain}(?![A-Za-z0-9_])", out), (name, plain)
        named += out != sql
    assert named >= 8                                  # 0006 0021 0022 0027 0028 0030 0031 0032 at least


@pytest.mark.unit
def test_rendering_maps_each_role_and_is_single_pass():
    sql = ("GRANT SELECT ON t TO registrar_ro, predictor_app; REVOKE ALL ON t FROM registrar_app, registrar_release; "
           "SELECT 1 FROM pg_roles WHERE rolname = 'registrar_filer'; -- registrar_owner, registrar_tracker")
    assert roles.render(sql, PFX) == (
        "GRANT SELECT ON t TO registrar_personal_ro, registrar_personal_predictor; "
        "REVOKE ALL ON t FROM registrar_personal_app, registrar_personal_release; "
        "SELECT 1 FROM pg_roles WHERE rolname = 'registrar_personal_filer'; -- registrar_personal_owner, registrar_personal_tracker")


@pytest.mark.unit
def test_rendering_does_not_touch_longer_identifiers():
    sql = "SELECT registrar_app_state, my_registrar_ro, registrar_ro2, registrar.registrar_ref FROM t"
    assert roles.render(sql, PFX) == sql


@pytest.mark.unit
def test_rendering_validates_prefix():
    with pytest.raises(ValueError):
        roles.render("SELECT 1", "bad")


# ------------------------------------------------------------------------------------------------ migrate (fake connection)
class FakeConn:
    def __init__(self, who):
        self.who, self.sql = who, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self

    def fetchone(self):
        return (self.who,)

    def __iter__(self):
        return iter([])

    @contextlib.contextmanager
    def transaction(self):
        yield


@pytest.mark.unit
def test_migrate_refuses_wrong_owner_and_names_the_expected_one(monkeypatch):
    monkeypatch.setattr(M.psycopg, "connect", lambda *a, **k: FakeConn("registrar_owner"))
    with pytest.raises(PermissionError, match="registrar_personal_owner"):
        M.migrate("dsn", "registrar", role_prefix=PFX)
    monkeypatch.setattr(M.psycopg, "connect", lambda *a, **k: FakeConn(PFX + "owner"))
    with pytest.raises(PermissionError, match="registrar_owner, not registrar_personal_owner"):
        M.migrate("dsn", "registrar")                      # plain default: a prefixed owner is refused


@pytest.mark.unit
def test_migrate_uses_the_process_prefix_by_default(monkeypatch):
    roles.use(PFX)
    monkeypatch.setattr(M.psycopg, "connect", lambda *a, **k: FakeConn("registrar_owner"))
    with pytest.raises(PermissionError, match="registrar_personal_owner"):
        M.migrate("dsn")


@pytest.mark.unit
def test_migrate_renders_sql_before_running_it(monkeypatch):
    conn = FakeConn(PFX + "owner")
    monkeypatch.setattr(M.psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(M.P, "recorded", lambda c: None)
    monkeypatch.setattr(M, "available", lambda plane="registrar": [(6, "x", "GRANT SELECT ON t TO registrar_ro, predictor_app")])
    assert M.migrate("dsn", "registrar", role_prefix=PFX) == [6]
    assert "GRANT SELECT ON t TO registrar_personal_ro, registrar_personal_predictor" in conn.sql
    assert not any("registrar_ro" in s and "personal" not in s for s in conn.sql if isinstance(s, str))


@pytest.mark.unit
def test_migrate_plain_runs_the_sql_untouched(monkeypatch):
    conn = FakeConn("registrar_owner")
    monkeypatch.setattr(M.psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(M.P, "recorded", lambda c: None)
    monkeypatch.setattr(M, "available", lambda plane="registrar": [(6, "x", "GRANT SELECT ON t TO registrar_ro, predictor_app")])
    assert M.migrate("dsn") == [6]
    assert "GRANT SELECT ON t TO registrar_ro, predictor_app" in conn.sql


# ------------------------------------------------------------------------------------------------ read-only reports
class RoConn:
    def __init__(self, who):
        self.who, self.closed = who, False

    def execute(self, sql):
        return self

    def fetchone(self):
        return {"u": self.who}

    def close(self):
        self.closed = True


@pytest.mark.unit
@pytest.mark.parametrize("mod,err", [(weekly, weekly.WeeklyError), (track_record, track_record.TrackRecordError)])
def test_reports_check_the_resolved_ro_role(mod, err, monkeypatch):
    monkeypatch.setattr(mod.psycopg, "connect", lambda *a, **k: RoConn("registrar_ro"))
    mod._connect("dsn")                                    # plain default: fine
    roles.use(PFX)
    with pytest.raises(err, match="registrar_personal_ro"):
        mod._connect("dsn")                                # the plain role is refused under a prefix
    monkeypatch.setattr(mod.psycopg, "connect", lambda *a, **k: RoConn(PFX + "ro"))
    mod._connect("dsn")


# ------------------------------------------------------------------------------------------------ doctor
class DocConn:
    def __init__(self):
        self.seen = []

    def execute(self, sql, params=None):
        self.sql = sql
        self.seen.append(params)
        return self

    def fetchone(self):
        return None if "FROM pg_roles" in self.sql else (False,)

    def fetchall(self):
        return []

    def __iter__(self):
        return iter([])


@pytest.mark.unit
def test_doctor_release_check_names_the_resolved_role():
    out = doctor.check_release(DocConn(), "registrar_app")
    assert any("registrar_release" in r.detail for r in out if r.name == "release role")
    roles.use(PFX)
    c = DocConn()
    out = doctor.check_release(c, PFX + "app")
    assert any(PFX + "release" in r.detail for r in out if r.name == "release role")
    assert (PFX + "release",) in c.seen


@pytest.mark.unit
def test_doctor_hub_custody_table_follows_the_prefix():
    assert set(doctor.hub_custody(PFX)) == {PFX + "filer", PFX + "tracker", PFX + "app", PFX + "ro", PFX + "predictor"}
    assert set(doctor.hub_custody("")) == {"registrar_filer", "registrar_tracker", "registrar_app", "registrar_ro", "predictor_app"}


# ------------------------------------------------------------------------------------------------ CLI
@pytest.mark.unit
def test_cli_flag_sets_prefix_and_messages_name_prefixed_roles(capsys):
    assert main(["--role-prefix", PFX, "migrate"]) == 1
    assert "registrar_personal_owner" in capsys.readouterr().out
    assert roles.current() == PFX


@pytest.mark.unit
def test_cli_env_sets_prefix(monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", PFX)
    assert main(["doctor"]) == 1
    assert roles.current() == PFX
    assert "registrar_personal_app" in capsys.readouterr().out


@pytest.mark.unit
def test_cli_default_messages_unchanged(capsys):
    assert main(["migrate"]) == 1
    out = capsys.readouterr().out
    assert "registrar_owner connection string" in out and roles.current() == ""


@pytest.mark.unit
def test_cli_invalid_prefix_is_usage_error(capsys):
    assert main(["--role-prefix", "Bad", "migrate"]) == 2
    assert "role_prefix" in capsys.readouterr().err


@pytest.mark.unit
def test_cli_pg_prefix_is_usage_error_with_a_clear_message(capsys):
    assert main(["--role-prefix", "pg_personal_", "migrate"]) == 2
    err = capsys.readouterr().err
    assert "pg_" in err and "reserved" in err


@pytest.mark.unit
def test_cli_empty_flag_forces_plain_names_over_env(monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_ROLE_PREFIX", PFX)
    assert main(["--role-prefix", "", "migrate"]) == 1
    assert roles.current() == ""
    assert "registrar_owner connection string" in capsys.readouterr().out


@pytest.mark.unit
def test_dsn_variable_names_are_unchanged_by_the_prefix():
    assert config.ROLE_VARS["owner"] == "REGISTRAR_OWNER_DSN" and config.ROLE_VARS["ro"] == "REGISTRAR_RO_DSN"
