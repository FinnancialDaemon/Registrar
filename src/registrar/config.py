"""Settings: the data home and the database connection strings, one per role (plan section 2).

Home: REGISTRAR_HOME (default ~/.registrar). DSNs: environment variables first, then KEY=VALUE lines in
<home>/secrets/db.env. EXCEPTION: the release DSN (registrar_release) is never read from db.env, the file every process of the
registrar reads; it comes from the environment or from <home>/secrets/release.env, which must be mode 600 and owned by the
current user. Secrets stay outside the repo; no DSN is ever logged."""
import os
import stat
from pathlib import Path

ROLE_VARS = {
    "owner": "REGISTRAR_OWNER_DSN",  # migrations only; no daemon uses it
    "app": "REGISTRAR_DSN",          # registrar_app: INSERT/SELECT on schema registrar
    "ro": "REGISTRAR_RO_DSN",        # registrar_ro: SELECT on both schemas
    "predictor": "REGISTRAR_PREDICTOR_DSN",  # predictor_app: full on schema predictor
    "filer": "REGISTRAR_FILER_DSN",          # registrar_filer: Registrar-Hub ingest job (plane=hub; migration 0032)
    "tracker": "REGISTRAR_TRACKER_DSN",      # registrar_tracker: Registrar-Hub tracking, gate and relay jobs (plane=hub; migration 0032)
    "release": "REGISTRAR_RELEASE_DSN",      # registrar_release: the only role that can release a held Counsel verdict (`gate release`)
}


def home() -> Path:
    """REGISTRAR_HOME, else ~/.registrar (plane registrar) or ~/.registrar-hub (plane hub)."""
    from . import plane
    default = "~/.registrar-hub" if plane.current() == "hub" else "~/.registrar"
    return Path(os.environ.get("REGISTRAR_HOME") or default).expanduser()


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


class ReleaseConfigError(RuntimeError):
    """The release DSN is configured unsafely (loose file mode, wrong owner, or in the shared db.env). The message never holds a DSN.
    `weak` is True when a file the barrier relies on is readable by others (doctor FAIL), False for a DSN merely ignored in db.env."""

    def __init__(self, msg: str, weak: bool = False):
        super().__init__(msg)
        self.weak = weak


RELEASE_VAR = ROLE_VARS["release"]


def release_env_path() -> Path:
    return home() / "secrets" / "release.env"


def _release_file() -> str | None:
    path = release_env_path()
    if not path.is_file():
        return None
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ReleaseConfigError(f"{path} must be readable by its owner only (mode 600, now {stat.S_IMODE(st.st_mode):o}): run `chmod 600 {path}`", weak=True)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ReleaseConfigError(f"{path} must be owned by the user that runs `registrar gate release`", weak=True)
    for line in path.read_text().splitlines():
        k, _, v = line.strip().partition("=")
        if k.strip() == RELEASE_VAR and v.strip():
            return v.strip()
    return None


def dsn(role: str) -> str | None:
    if role not in ROLE_VARS:
        raise ValueError(f"unknown role {role!r}; one of {sorted(ROLE_VARS)}")
    var = ROLE_VARS[role]
    if role == "release":
        found = (os.environ.get(var) or "").strip() or _release_file()
        if not found and _secrets_file().get(var):
            raise ReleaseConfigError(f"{var} is set in the shared {home() / 'secrets' / 'db.env'}, which every registrar process reads: it is ignored there. "
                                     f"Move it to {release_env_path()} (mode 600) or export it only for the release command")
        return found or None
    return (os.environ.get(var) or "").strip() or _secrets_file().get(var) or None
