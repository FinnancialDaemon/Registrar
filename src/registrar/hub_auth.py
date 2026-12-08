"""Tokens of the Hub's read API, following the siblings' pattern (DataFeeder/EventHub `auth.py`): opaque bearer strings
`rg_<id>_<secret>`, only a SHA-256 of the secret is stored (the secret is 256 bits of randomness), a SQLite file `api-auth.db` created
mode 600 (default <home>/secrets), expiry (`--ttl` is required, no default, at most 90 days), rotation (optional grace of at most one day), revocation, an audit table that never holds a secret or a body.
The only scope is `read`; the API has no write route. Tokens are created by the person at the CLI on this machine
(`registrar --plane hub token create NAME`); there is no network route to create one."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

PREFIX = "rg"
SCOPES = frozenset({"read"})
DAY = timedelta(days=1)
MAX_TTL = 90 * DAY
MAX_GRACE = DAY                       # an old secret never outlives a rotation by more than this
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}\Z")
ID_RE = re.compile(r"^[0-9a-f]{16}\Z")
SECRET_RE = re.compile(r"^[0-9a-f]{64}\Z")
TTL_RE = re.compile(r"^([0-9]+)([dhm])\Z")
SCHEMA_VERSION = 2
UPGRADE_1_TO_2 = [          # one transaction (BEGIN IMMEDIATE): all or nothing
    "ALTER TABLE tokens ADD COLUMN prev_hash TEXT",
    "ALTER TABLE tokens ADD COLUMN prev_valid_until TEXT",
    "ALTER TABLE tokens ADD COLUMN ttl_seconds INTEGER",
    "UPDATE tokens SET ttl_seconds = MIN(CAST((julianday(expires_at) - julianday(created_at)) * 86400 AS INTEGER), 7776000)",
]
SCHEMA = """
CREATE TABLE tokens (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, scopes TEXT NOT NULL, secret_hash TEXT NOT NULL, prev_hash TEXT, prev_valid_until TEXT, ttl_seconds INTEGER,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT, call_count INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX tokens_active_name ON tokens(name) WHERE revoked_at IS NULL;
CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, token_id TEXT, name TEXT, event TEXT NOT NULL, detail TEXT NOT NULL, ok INTEGER NOT NULL);
PRAGMA user_version = 2;
"""


class AuthError(Exception):
    token_id = None


@dataclass(frozen=True)
class TokenInfo:
    id: str
    name: str
    scopes: tuple
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None
    call_count: int

    def status(self, now: datetime) -> str:
        return "revoked" if self.revoked_at else ("expired" if now >= self.expires_at else "active")


@dataclass(frozen=True)
class AuditRow:
    id: int
    at: datetime
    token_id: str | None
    name: str | None
    event: str
    detail: str
    ok: bool


def parse_ttl(text) -> timedelta:
    m = TTL_RE.match(str(text).strip())
    if not m:
        raise AuthError("bad ttl: use a number and d, h or m (for example 30d)")
    try:
        ttl = timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: int(m.group(1))})
    except OverflowError:
        raise AuthError("ttl too large") from None
    if ttl <= timedelta(0):
        raise AuthError("ttl must be positive")
    return ttl


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _from(text):
    return datetime.fromisoformat(text) if text else None


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _parse(token):
    if not isinstance(token, str):
        return None
    parts = token.split("_", 2)
    if len(parts) != 3 or parts[0] != PREFIX or not ID_RE.match(parts[1]) or not SECRET_RE.match(parts[2]):
        return None
    return parts[1], parts[2]


class AuthStore:
    def __init__(self, path, clock):
        self.clock = clock
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        os.chmod(self.path, 0o600)
        self._db = sqlite3.connect(self.path, timeout=15.0)
        self._db.row_factory = sqlite3.Row
        try:
            v = self._db.execute("PRAGMA user_version").fetchone()[0]
            if v == 0:
                self._db.executescript(SCHEMA)
            elif v == 1:      # v1 had no rotation: add the columns in place, atomically, safe against a concurrent opener
                self._db.isolation_level = None
                try:
                    self._db.execute("BEGIN IMMEDIATE")
                    try:
                        if self._db.execute("PRAGMA user_version").fetchone()[0] == 1:
                            for stmt in UPGRADE_1_TO_2:
                                self._db.execute(stmt)
                            self._db.execute("PRAGMA user_version = 2")
                        self._db.execute("COMMIT")
                    except BaseException:
                        self._db.execute("ROLLBACK")
                        raise
                finally:
                    self._db.isolation_level = ""
            elif v != SCHEMA_VERSION:
                raise AuthError(f"unknown auth database schema version {v}; refusing to use it")
        except BaseException:
            self._db.close()
            raise

    def close(self):
        self._db.close()

    def _now(self) -> datetime:
        return self.clock.now().astimezone(timezone.utc)

    def _audit(self, event, *, token_id=None, name=None, detail="", ok=True):
        self._db.execute("INSERT INTO audit (at, token_id, name, event, detail, ok) VALUES (?,?,?,?,?,?)",
                         (_ts(self._now()), token_id, name if isinstance(name, str) and NAME_RE.match(name) else None, event, detail, 1 if ok else 0))

    def _deny(self, event, message, **ctx):
        with self._db:
            self._audit(event, detail=message, ok=False, **ctx)
        raise AuthError(message)

    def _info(self, r) -> TokenInfo:
        return TokenInfo(r["id"], r["name"], tuple(json.loads(r["scopes"])), _from(r["created_at"]), _from(r["expires_at"]),
                         _from(r["revoked_at"]), _from(r["last_used_at"]), r["call_count"])

    def create(self, name, scopes=("read",), ttl=None, deliver=None):
        """(id, token string); the string is shown once and never stored. `deliver(token)`, when given, runs INSIDE the transaction after
        the row is written: if it raises, nothing is committed (no token nobody holds)."""
        if not isinstance(name, str) or not NAME_RE.match(name):
            self._deny("create", "bad token name: use lowercase letters, digits, '-', '_' or '.' (max 40)")
        scopes = sorted(set(scopes))
        if not scopes or any(s not in SCOPES for s in scopes):
            self._deny("create", f"scope not allowed (known: {', '.join(sorted(SCOPES))})", name=name)
        if ttl is None or (isinstance(ttl, str) and not ttl.strip()):
            self._deny("create", "ttl is required (no default): for example --ttl 30d, at most 90d", name=name)
        try:
            ttl = parse_ttl(ttl)
        except AuthError as e:
            self._deny("create", str(e), name=name)
        if ttl > MAX_TTL:
            self._deny("create", f"ttl too long: the maximum is {MAX_TTL.days} days", name=name)
        if self._db.execute("SELECT 1 FROM tokens WHERE name=? AND revoked_at IS NULL", (name,)).fetchone():
            self._deny("create", f"an active token named {name!r} exists; revoke it first", name=name)
        tid, secret, now = secrets.token_hex(8), secrets.token_hex(32), self._now()
        with self._db:
            self._db.execute("INSERT INTO tokens (id, name, scopes, secret_hash, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                             (tid, name, json.dumps(scopes), _sha(secret), _ts(now), _ts(now + ttl)))
            self._db.execute("UPDATE tokens SET ttl_seconds=? WHERE id=?", (int(ttl.total_seconds()), tid))
            self._audit("create", token_id=tid, name=name, detail=f"scopes={','.join(scopes)} ttl={ttl}")
            if deliver is not None:
                deliver(f"{PREFIX}_{tid}_{secret}")
        return tid, f"{PREFIX}_{tid}_{secret}"

    def verify(self, token, required_scope=None) -> TokenInfo:
        def fail(public, detail, tid=None, name=None):
            with self._db:
                self._audit("verify", token_id=tid, name=name, detail=detail, ok=False)
            e = AuthError(public)
            e.token_id = tid
            raise e

        parsed = _parse(token)
        if parsed is None:
            fail("invalid token", "malformed token")
        tid, secret = parsed
        row = self._db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone()
        if row is None:
            fail("invalid token", "unknown token id", tid)
        digest, ok = _sha(secret), False
        ok = hmac.compare_digest(digest, row["secret_hash"])
        if not ok and row["prev_hash"] and self._now() < _from(row["prev_valid_until"]):      # a rotation's grace period
            ok = hmac.compare_digest(digest, row["prev_hash"])
        if not ok:
            fail("invalid token", "wrong secret", tid, row["name"])
        info, now = self._info(row), self._now()
        if info.revoked_at is not None:
            fail("token revoked", "revoked token used", tid, row["name"])
        if now >= info.expires_at:
            fail("token expired", "expired token used", tid, row["name"])
        if required_scope is not None and required_scope not in info.scopes:
            fail(f"missing scope: {required_scope}", f"scope {required_scope} not held", tid, row["name"])
        with self._db:
            self._db.execute("UPDATE tokens SET last_used_at=?, call_count=call_count+1 WHERE id=?", (_ts(now), tid))
        return self._info(self._db.execute("SELECT * FROM tokens WHERE id=?", (tid,)).fetchone())

    def audit_call(self, info: TokenInfo, endpoint: str, status: int):
        with self._db:
            self._audit("call", token_id=info.id, name=info.name, detail=f"{endpoint} -> {status}", ok=status < 400)

    def audit_denied(self, error: AuthError, endpoint: str, status: int):
        row = self._db.execute("SELECT * FROM tokens WHERE id=?", (error.token_id,)).fetchone() if error.token_id else None
        if row is not None:
            self.audit_call(self._info(row), endpoint, status)

    def list(self):
        return [self._info(r) for r in self._db.execute("SELECT * FROM tokens ORDER BY created_at, name")]

    def revoke(self, selector):
        row = self._db.execute("SELECT * FROM tokens WHERE id=? OR name=? ORDER BY (revoked_at IS NULL) DESC, created_at DESC LIMIT 1",
                               (selector, selector)).fetchone()
        if row is None:
            raise AuthError("no such token")
        if row["revoked_at"] is not None:
            self._deny("revoke", "token is already revoked", token_id=row["id"], name=row["name"])
        with self._db:
            self._db.execute("UPDATE tokens SET revoked_at=? WHERE id=?", (_ts(self._now()), row["id"]))
            self._audit("revoke", token_id=row["id"], name=row["name"])
        return row["id"]

    def rotate(self, selector, grace=timedelta(0), deliver=None):
        """New secret, same id, scopes and lifetime (expiry restarts from now, the lifetime never grows). Refused for a revoked or an
        expired token. The old secret stays valid for `grace` (at most one day, never past its own expiry). `grace` is a timedelta or
        the CLI's text (parsed here so a bad value is audited). `deliver(token)`, when given, runs INSIDE the transaction after the row is
        updated: if it raises, nothing is committed (the old secret stays the live one). Returns (id, token string)."""
        row = self._db.execute("SELECT * FROM tokens WHERE id=? OR name=? ORDER BY (revoked_at IS NULL) DESC, created_at DESC LIMIT 1",
                               (selector, selector)).fetchone()
        if row is None:
            raise AuthError("no such token")
        ctx = {"token_id": row["id"], "name": row["name"]}
        if isinstance(grace, str):
            try:
                grace = parse_ttl(grace)
            except AuthError as e:
                self._deny("rotate", f"bad grace: {e}", **ctx)
        if row["revoked_at"] is not None:
            self._deny("rotate", "token is revoked", **ctx)
        now, old_expiry = self._now(), _from(row["expires_at"])
        if now >= old_expiry:
            self._deny("rotate", "token is expired: create a new one", **ctx)
        if grace < timedelta(0):
            self._deny("rotate", "grace cannot be negative", **ctx)
        if grace > MAX_GRACE:
            self._deny("rotate", f"grace too long: the maximum is {MAX_GRACE}", **ctx)
        secret = secrets.token_hex(32)
        lifetime = min(timedelta(seconds=row["ttl_seconds"]) if row["ttl_seconds"] else old_expiry - _from(row["created_at"]), MAX_TTL)
        prev_hash, prev_until = (row["secret_hash"], _ts(min(now + grace, old_expiry))) if grace > timedelta(0) else (None, None)
        with self._db:
            self._db.execute("UPDATE tokens SET secret_hash=?, prev_hash=?, prev_valid_until=?, expires_at=? WHERE id=?",
                             (_sha(secret), prev_hash, prev_until, _ts(now + lifetime), row["id"]))
            self._audit("rotate", detail=f"grace={grace}", **ctx)
            if deliver is not None:
                deliver(f"{PREFIX}_{row['id']}_{secret}")
        return row["id"], f"{PREFIX}_{row['id']}_{secret}"

    def audit(self):
        return [AuditRow(r["id"], _from(r["at"]), r["token_id"], r["name"], r["event"], r["detail"], bool(r["ok"]))
                for r in self._db.execute("SELECT * FROM audit ORDER BY id")]
