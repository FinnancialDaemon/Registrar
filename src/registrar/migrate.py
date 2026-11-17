"""Idempotent migrations, run as registrar_owner. Files migrations/NNNN_name.sql are applied in order, each in its own
transaction, and recorded in registrar.schema_migrations; applied ones are never re-run."""
import re
from importlib import resources

import psycopg

OWNER = "registrar_owner"
LOCK_KEY = 7_352_001  # advisory lock: one migrator at a time


def available() -> list[tuple[int, str, str]]:
    out = []
    for f in resources.files("registrar").joinpath("migrations").iterdir():
        m = re.fullmatch(r"(\d{4})_(\w+)\.sql", f.name)
        if m:
            out.append((int(m.group(1)), m.group(2), f.read_text()))
    return sorted(out)


def migrate(dsn: str) -> list[int]:
    """Apply pending migrations; return the versions applied (empty when up to date)."""
    applied: list[int] = []
    with psycopg.connect(dsn, autocommit=True) as c:
        who = c.execute("SELECT current_user").fetchone()[0]
        if who != OWNER:
            raise PermissionError(f"migrations run as {OWNER}, not {who}")
        c.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            c.execute("CREATE SCHEMA IF NOT EXISTS registrar")
            c.execute("CREATE TABLE IF NOT EXISTS registrar.schema_migrations ("
                      " version integer PRIMARY KEY, name text NOT NULL,"
                      " ingest_time timestamptz NOT NULL DEFAULT clock_timestamp())")
            done = {r[0] for r in c.execute("SELECT version FROM registrar.schema_migrations")}
            for version, name, sql in available():
                if version in done:
                    continue
                with c.transaction():
                    c.execute(sql)  # type: ignore[arg-type]
                    c.execute("INSERT INTO registrar.schema_migrations (version, name) VALUES (%s, %s)", (version, name))
                applied.append(version)
        finally:
            c.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    return applied
