"""Settings: the data home and the database connection strings, one per role (plan section 2).

Home: REGISTRAR_HOME (default ~/.registrar). DSNs: environment variables first, then KEY=VALUE lines in
<home>/secrets/db.env. Secrets stay outside the repo; no DSN is ever logged."""
import os
from pathlib import Path

ROLE_VARS = {
    "owner": "REGISTRAR_OWNER_DSN",  # migrations only; no daemon uses it
    "app": "REGISTRAR_DSN",          # registrar_app: INSERT/SELECT on schema registrar
    "ro": "REGISTRAR_RO_DSN",        # registrar_ro: SELECT on both schemas
    "predictor": "REGISTRAR_PREDICTOR_DSN",  # predictor_app: full on schema predictor
    "release": "REGISTRAR_RELEASE_DSN",      # registrar_release: the only role that can release a held Counsel verdict (`gate release`)
}


def home() -> Path:
    return Path(os.environ.get("REGISTRAR_HOME") or "~/.registrar").expanduser()


def _secrets_file() -> dict[str, str]:
    path = home() / "secrets" / "db.env"
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    return out


def dsn(role: str) -> str | None:
    if role not in ROLE_VARS:
        raise ValueError(f"unknown role {role!r}; one of {sorted(ROLE_VARS)}")
    var = ROLE_VARS[role]
    return (os.environ.get(var) or "").strip() or _secrets_file().get(var) or None
