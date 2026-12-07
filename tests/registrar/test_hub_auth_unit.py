"""Read-API tokens (the siblings' pattern: `rg_<id>_<secret>`, only a hash stored, scope `read`, expiry, revocation, audit without secrets)."""
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from registrar import hub_auth as A

pytestmark = pytest.mark.unit
T0 = datetime(2026, 3, 3, 12, tzinfo=timezone.utc)


class Clk:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t


@pytest.fixture()
def store(tmp_path):
    return A.AuthStore(tmp_path / "secrets" / "api-auth.db", Clk())


def test_create_verify_and_the_file_is_private(store, tmp_path):
    tid, token = store.create("desk-reader", scopes=("read",), ttl="30d")
    assert token.startswith(f"rg_{tid}_") and store.verify(token, "read").name == "desk-reader"
    assert stat.S_IMODE(os.stat(tmp_path / "secrets" / "api-auth.db").st_mode) == 0o600
    secret = token.rsplit("_", 1)[1]
    assert secret not in (tmp_path / "secrets" / "api-auth.db").read_bytes().decode("latin-1")     # only a hash is stored


def test_only_the_read_scope_exists_and_a_wrong_scope_is_refused(store):
    with pytest.raises(A.AuthError, match="scope"):
        store.create("w", scopes=("write",), ttl="30d")
    _, token = store.create("r", scopes=("read",), ttl="30d")
    with pytest.raises(A.AuthError, match="missing scope"):
        store.verify(token, "admin")


def test_bad_tokens_expiry_and_revocation(store):
    tid, token = store.create("r", ttl="1h")
    for bad in ("", "x", "rg_" + "0" * 16 + "_" + "0" * 64, token[:-1] + ("0" if token[-1] != "0" else "1")):
        with pytest.raises(A.AuthError, match="invalid token"):
            store.verify(bad, "read")
    store.clock.t = T0 + timedelta(hours=2)
    with pytest.raises(A.AuthError, match="expired"):
        store.verify(token, "read")
    store.clock.t = T0
    store.revoke(tid)
    with pytest.raises(A.AuthError, match="revoked"):
        store.verify(token, "read")


def test_ttl_is_capped_and_names_are_checked(store):
    with pytest.raises(A.AuthError, match="ttl too long"):
        store.create("r", ttl="365d")
    with pytest.raises(A.AuthError, match="bad token name"):
        store.create("Bad Name", ttl="1d")
    store.create("dup", ttl="1d")
    with pytest.raises(A.AuthError, match="active token"):
        store.create("dup", ttl="1d")


def test_audit_never_holds_a_secret(store):
    _, token = store.create("r", ttl="30d")
    secret = token.rsplit("_", 1)[1]
    with pytest.raises(A.AuthError):
        store.verify("rg_" + token.split("_")[1] + "_" + "f" * 64, "read")
    store.verify(token, "read")
    assert all(secret not in (r.detail or "") and "f" * 64 not in (r.detail or "") for r in store.audit())


def test_ttl_is_required_with_no_default_and_capped_at_90_days(store):
    with pytest.raises(A.AuthError, match="ttl is required"):
        store.create("r")
    with pytest.raises(A.AuthError, match="ttl is required"):
        store.create("r", ttl="")
    assert not hasattr(A, "DEFAULT_TTL")
    store.create("ok90", ttl="90d")
    with pytest.raises(A.AuthError, match="ttl too long"):
        store.create("r91", ttl="91d")
    assert any(r.event == "create" and not r.ok and "ttl is required" in r.detail for r in store.audit())


def test_rotate_replaces_the_secret_keeps_id_scopes_and_lifetime(store):
    tid, old = store.create("r", ttl="10d")
    store.clock.t = T0 + timedelta(days=4)
    rid, new = store.rotate("r")
    assert rid == tid and new != old and new.startswith(f"rg_{tid}_")
    with pytest.raises(A.AuthError, match="invalid token"):
        store.verify(old, "read")                                         # no grace: the old secret dies at once
    info = store.verify(new, "read")
    assert info.expires_at == store.clock.t + timedelta(days=10) and info.scopes == ("read",)
    assert secret_not_stored(store, new)


def secret_not_stored(store, token):
    secret = token.rsplit("_", 1)[1]
    return all(secret not in (r.detail or "") for r in store.audit())


def test_rotate_grace_keeps_the_old_secret_until_it_ends_and_is_capped_at_one_day(store):
    _, old = store.create("r", ttl="10d")
    with pytest.raises(A.AuthError, match="grace too long"):
        store.rotate("r", grace=timedelta(days=1, seconds=1))
    with pytest.raises(A.AuthError, match="negative"):
        store.rotate("r", grace=timedelta(seconds=-1))
    _, new = store.rotate("r", grace=timedelta(days=1))
    store.verify(old, "read")
    store.verify(new, "read")
    store.clock.t = T0 + timedelta(days=1, seconds=1)
    with pytest.raises(A.AuthError, match="invalid token"):
        store.verify(old, "read")
    store.verify(new, "read")


def test_rotate_refuses_a_revoked_or_unknown_token(store):
    tid, _ = store.create("r", ttl="1d")
    store.revoke(tid)
    with pytest.raises(A.AuthError, match="revoked"):
        store.rotate("r")
    with pytest.raises(A.AuthError, match="no such token"):
        store.rotate("nobody")


def test_a_version_1_auth_database_is_upgraded_in_place(tmp_path):
    import sqlite3
    path = tmp_path / "secrets" / "api-auth.db"
    path.parent.mkdir()
    db = sqlite3.connect(path)
    db.executescript("""
CREATE TABLE tokens (id TEXT PRIMARY KEY, name TEXT NOT NULL, scopes TEXT NOT NULL, secret_hash TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT, call_count INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX tokens_active_name ON tokens(name) WHERE revoked_at IS NULL;
CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, token_id TEXT, name TEXT, event TEXT NOT NULL, detail TEXT NOT NULL, ok INTEGER NOT NULL);
PRAGMA user_version = 1;""")
    db.commit()
    db.close()
    st = A.AuthStore(path, Clk())
    _, token = st.create("r", ttl="1d")
    st.rotate("r", grace=timedelta(hours=1))
    assert st.verify(token, "read").name == "r"
