"""Shared fixtures. Postgres tests need the registrar_test database and the five roles (scripts/create_pg_role.sql);
their DSNs come from REGISTRAR_TEST_{OWNER,APP,RO,PREDICTOR,RELEASE}_DSN, or from ~/.config/registrar/test.env (outside the
repo). Without them the `postgres` tests skip, and a skipped run does NOT verify the append-only claim."""
import os
import socket
from pathlib import Path

import pytest

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
ENV_FILE = Path(os.environ.get("REGISTRAR_TEST_ENV", "~/.config/registrar/test.env")).expanduser()
KEYS = ("OWNER", "APP", "RO", "PREDICTOR", "RELEASE")
HUB_KEYS = ("HUB_OWNER", "HUB_APP", "HUB_RO", "HUB_FILER", "HUB_TRACKER")   # a SEPARATE database made for plane=hub (e.g. registrar_hub_test); the Hub tests skip without it


def _load():
    out = {k: os.environ.get(f"REGISTRAR_TEST_{k}_DSN", "").strip() for k in KEYS + HUB_KEYS}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            name, _, val = line.partition("=")
            for k in KEYS + HUB_KEYS:
                if name.strip() == f"REGISTRAR_TEST_{k}_DSN" and not out[k]:
                    out[k] = val.strip()
    return out


TEST_DSNS = _load()
MAIN_DSNS = {k: TEST_DSNS[k] for k in KEYS}


def pg_skip_reason():
    if not all(MAIN_DSNS.values()):
        return "set REGISTRAR_TEST_{OWNER,APP,RO,PREDICTOR,RELEASE}_DSN (or ~/.config/registrar/test.env) to run Postgres tests"
    try:
        import psycopg

        with psycopg.connect(TEST_DSNS["OWNER"], connect_timeout=3):
            pass
    except Exception as e:  # noqa: BLE001
        return f"test database not reachable: {e}"
    return None


def pytest_collection_modifyitems(config, items):
    reason = pg_skip_reason()
    if reason:
        skip = pytest.mark.skip(reason=reason)
        for item in items:
            if "postgres" in item.keywords:
                item.add_marker(skip)


@pytest.fixture(autouse=True)
def temp_home(tmp_path, monkeypatch):
    """Tests never touch the real ~/.registrar or a real DSN."""
    home = tmp_path / "registrar_home"
    home.mkdir()
    monkeypatch.setenv("REGISTRAR_HOME", str(home))
    for var in ("REGISTRAR_DSN", "REGISTRAR_OWNER_DSN", "REGISTRAR_RO_DSN", "REGISTRAR_PREDICTOR_DSN", "REGISTRAR_RELEASE_DSN"):
        monkeypatch.delenv(var, raising=False)
    return home


@pytest.fixture(autouse=True)
def reset_plane():
    from registrar import plane

    plane.use("registrar")
    yield
    plane.use("registrar")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded(self, address, *args, **kwargs):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) else address
            if host not in LOOPBACK:
                raise RuntimeError(f"network access blocked in tests: {host}")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(scope="session")
def pg():
    """The test database, rebuilt from empty once per session by `registrar migrate` as the owner. Returns the DSNs."""
    import psycopg

    from registrar.migrate import migrate

    with psycopg.connect(TEST_DSNS["OWNER"], autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    migrate(TEST_DSNS["OWNER"])
    return dict(MAIN_DSNS)


@pytest.fixture(scope="session")
def hub_pg():
    """The Hub test database (plane=hub), rebuilt from empty once per session by `registrar migrate --plane hub`. Returns
    {"OWNER", "APP", "RO", "FILER", "TRACKER"} DSNs. Skips when REGISTRAR_TEST_HUB_{OWNER,APP,RO,FILER,TRACKER}_DSN are not set."""
    import psycopg

    from registrar.migrate import migrate

    if not all(TEST_DSNS[k] for k in HUB_KEYS):
        pytest.skip("set REGISTRAR_TEST_HUB_{OWNER,APP,RO,FILER,TRACKER}_DSN (a separate database) to run the Hub Postgres tests")
    with psycopg.connect(TEST_DSNS["HUB_OWNER"], autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    migrate(TEST_DSNS["HUB_OWNER"], "hub")
    return {k.removeprefix("HUB_"): TEST_DSNS[k] for k in HUB_KEYS}


def connect(dsn, **kw):
    import psycopg

    return psycopg.connect(dsn, autocommit=True, **kw)
