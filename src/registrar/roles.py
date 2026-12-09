"""Role names: the one setting `role_prefix` (flag `--role-prefix`, env REGISTRAR_ROLE_PREFIX, or the same key in <home>/secrets/db.env).

Empty (the default) means today's plain names (registrar_owner, registrar_app, registrar_ro, registrar_release, predictor_app,
registrar_filer, registrar_tracker). A prefix such as `registrar_personal_` gives registrar_personal_owner|app|ro|release|predictor
(plus filer|tracker, which `scripts/create_pg_role.sql` does not create in prefixed mode). The migrations are written with the plain
names; `render` maps them to the resolved names before they run, so with no prefix the SQL is byte-identical to before.
The DSN variable names (REGISTRAR_*_DSN) never change."""
from __future__ import annotations

import os
import re

PLAIN = {"owner": "registrar_owner", "app": "registrar_app", "ro": "registrar_ro", "predictor": "predictor_app",
         "release": "registrar_release", "filer": "registrar_filer", "tracker": "registrar_tracker"}
SUFFIX = {"owner": "owner", "app": "app", "ro": "ro", "predictor": "predictor", "release": "release", "filer": "filer", "tracker": "tracker"}
ENV_VAR = "REGISTRAR_ROLE_PREFIX"
MAX_PREFIX = 41          # 40 characters plus the closing underscore (the role script's limit); longest suffix is 9, so names stay under 63
_PREFIX_RE = re.compile(r"[a-z][a-z0-9_]*_")

_current = ""


def validate(prefix: str) -> str:
    """Return the prefix when valid: empty, or lowercase letters, digits and underscores, starting with a letter, ending with an
    underscore, at most 41 characters, and making no plain role name."""
    if prefix == "":
        return ""
    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix) or len(prefix) > MAX_PREFIX:
        raise ValueError(f"role_prefix {prefix!r} is invalid: lowercase letters, digits and _, starting with a letter, ending with _, "
                         f"at most {MAX_PREFIX} characters (or empty for the plain role names)")
    if prefix.startswith("pg_"):
        raise ValueError(f"role_prefix {prefix!r} is reserved: names starting with pg_ belong to PostgreSQL; use a different prefix")
    if set(names_unchecked(prefix).values()) & set(PLAIN.values()):
        raise ValueError(f"role_prefix {prefix!r} would make a plain role name (registrar_*, predictor_app); use a different prefix")
    return prefix


def names_unchecked(prefix: str) -> dict[str, str]:
    return dict(PLAIN) if prefix == "" else {k: prefix + s for k, s in SUFFIX.items()}


def names(prefix: str | None = None) -> dict[str, str]:
    return names_unchecked(validate(_current if prefix is None else prefix))


def name(role: str, prefix: str | None = None) -> str:
    n = names(prefix)
    if role not in n:
        raise ValueError(f"unknown role {role!r}; one of {sorted(n)}")
    return n[role]


def use(prefix: str) -> None:
    global _current
    _current = validate(prefix)


def current() -> str:
    return _current


def resolve(flag: str | None) -> str:
    """The first of: the flag (given, even empty: `--role-prefix ""` forces plain names), REGISTRAR_ROLE_PREFIX (set, even empty),
    <home>/secrets/db.env; else empty. Every value is stripped."""
    from . import config
    if flag is not None:
        p = flag.strip()
    elif ENV_VAR in os.environ:
        p = os.environ[ENV_VAR].strip()
    else:
        p = config._secrets_file().get(ENV_VAR, "").strip()
    return validate(p)


_PLAIN_RE = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(sorted(PLAIN.values(), key=len, reverse=True)) + r")(?![A-Za-z0-9_])")


def render(sql: str, prefix: str | None = None) -> str:
    """The migration SQL with every plain role name replaced by the resolved one (whole identifiers only, one pass).
    No prefix: the text is returned unchanged."""
    n = names(prefix)
    if n == PLAIN:
        return sql
    back = {v: n[k] for k, v in PLAIN.items()}
    return _PLAIN_RE.sub(lambda m: back[m.group(1)], sql)
