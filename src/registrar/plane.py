"""The plane: which instance of the Registrar software this process is (registrar-hub.md section 2).

`registrar` = the personal instance (money, orders, decisions; v1.4 behaviour). `hub` = Registrar-Hub (S13): the shared thesis record,
no money. Selected by `--plane {registrar,hub}` or REGISTRAR_PLANE (flag first); default `registrar`, so every existing setup is
unchanged. (`--instance` keeps its v1.4 meaning: a source Analysts instance_id filter.) The plane is also recorded in the database
(`registrar.meta`, key `plane`, migration 0027); a database made for one plane refuses to open under the other. A database that
predates 0027 and has no record is a `registrar` database."""
from __future__ import annotations

import os

PLANES = ("registrar", "hub")
DEFAULT = "registrar"

# commands each plane registers; anything else exits non-zero with `refused: plane=<plane>`
HUB_COMMANDS = ("migrate", "doctor", "ingest", "track", "settings", "gate-snapshot", "serve", "token", "relay")
HUB_ONLY = ("ingest", "settings", "gate-snapshot", "serve", "token", "relay")

_current = DEFAULT


class PlaneRefused(RuntimeError):
    """A command or a database does not belong to this plane."""


def resolve(flag: str | None) -> str:
    p = flag or (os.environ.get("REGISTRAR_PLANE") or "").strip() or DEFAULT
    if p not in PLANES:
        raise ValueError(f"unknown plane {p!r}; one of {list(PLANES)}")
    return p


def use(p: str) -> None:
    global _current
    if p not in PLANES:
        raise ValueError(f"unknown plane {p!r}")
    _current = p


def current() -> str:
    return _current


def refuse_under_hub(what: str) -> None:
    """Library-level guard for money, order, portfolio and decision code: refused under plane=hub."""
    if _current == "hub":
        raise PlaneRefused(f"refused: plane=hub ({what} is a money/order command)")


def command_allowed(plane: str, cmd: str) -> bool:
    if plane == "hub":
        return cmd in HUB_COMMANDS
    return cmd not in HUB_ONLY


def recorded(conn) -> str | None:
    """The plane a database was made for: its meta row; `registrar` for a legacy database (migrated, no meta); None when empty."""
    if conn.execute("SELECT to_regclass('registrar.meta')").fetchone()[0]:
        r = conn.execute("SELECT value FROM registrar.meta WHERE key = 'plane' ORDER BY id LIMIT 1").fetchone()
        if r:
            return r[0]
    if conn.execute("SELECT to_regclass('registrar.schema_migrations')").fetchone()[0] and \
            conn.execute("SELECT count(*) FROM registrar.schema_migrations").fetchone()[0]:
        return DEFAULT
    return None


def verify(conn, expected: str | None = None) -> None:
    want = expected or _current
    got = recorded(conn)
    if got is not None and got != want:
        raise PlaneRefused(f"refused: this database belongs to plane={got}, this process runs plane={want}")
