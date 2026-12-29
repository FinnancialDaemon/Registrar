"""Idempotent migrations, run as registrar_owner. Files migrations/NNNN_name.sql are applied in order, each in its own
transaction, and recorded in registrar.schema_migrations; applied ones are never re-run."""
import re
from importlib import resources

import psycopg

from . import plane as P
from . import roles

OWNER = "registrar_owner"        # the plain default; the owner actually required is roles.name("owner") (setting role_prefix)
LOCK_KEY = 7_352_001  # advisory lock: one migrator at a time


META_VERSION = 27          # creates registrar.meta; the plane row is written in the same transaction
MONEY_MIGRATIONS = {24}    # real fills: skipped under plane=hub (the Hub holds no money tables)
HUB_ONLY_MIGRATIONS = {28, 29, 30, 31, 32, 33} # the Hub's idea/draft/thesis tables: not created under plane=registrar


def applies(version: int, plane: str) -> bool:
    if plane == "hub":
        return version not in MONEY_MIGRATIONS
    return version not in HUB_ONLY_MIGRATIONS


def available(plane: str = "registrar") -> list[tuple[int, str, str]]:
    out = []
    for f in resources.files("registrar").joinpath("migrations").iterdir():
        m = re.fullmatch(r"(\d{4})_(\w+)\.sql", f.name)
        if m and applies(int(m.group(1)), plane):
            out.append((int(m.group(1)), m.group(2), f.read_text()))
    return sorted(out)


def migrate(dsn: str, plane: str = "registrar", role_prefix: str | None = None) -> list[int]:
    """Apply pending migrations of `plane`; return the versions applied (empty when up to date). A database made for the other
    plane, or a legacy (pre-0027) database asked to become a hub, is refused. `role_prefix` (default: the process setting, empty = plain
    role names) names the owner that must run this and the roles the migrations grant to."""
    prefix = roles.validate(roles.current() if role_prefix is None else role_prefix)
    owner = roles.name("owner", prefix)
    if plane not in P.PLANES:
        raise ValueError(f"unknown plane {plane!r}")
    applied: list[int] = []
    with psycopg.connect(dsn, autocommit=True) as c:
        who = c.execute("SELECT current_user").fetchone()[0]
        if who != owner:
            raise PermissionError(f"migrations run as {owner}, not {who}")
        have = P.recorded(c)
        if have is not None and have != plane:
            raise P.PlaneRefused(f"refused: this database belongs to plane={have}, migrate was asked for plane={plane}")
        c.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            c.execute("CREATE SCHEMA IF NOT EXISTS registrar")
            c.execute("CREATE TABLE IF NOT EXISTS registrar.schema_migrations ("
                      " version integer PRIMARY KEY, name text NOT NULL,"
                      " ingest_time timestamptz NOT NULL DEFAULT clock_timestamp())")
            done = {r[0] for r in c.execute("SELECT version FROM registrar.schema_migrations")}
            for version, name, sql in available(plane):
                if version in done:
                    continue
                with c.transaction():
                    c.execute(roles.render(sql, prefix))  # type: ignore[arg-type]
                    if version == META_VERSION:
                        c.execute("INSERT INTO registrar.meta (key, value) VALUES ('plane', %s)", (plane,))
                    c.execute("INSERT INTO registrar.schema_migrations (version, name) VALUES (%s, %s)", (version, name))
                applied.append(version)
        finally:
            c.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    return applied
