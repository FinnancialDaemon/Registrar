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


def test_a_version_1_auth_database_is_upgraded_in_place_keeping_every_row(tmp_path):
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
    import hashlib
    secret = "a" * 64
    tid = "0123456789abcdef"
    db.execute("INSERT INTO tokens VALUES (?,?,?,?,?,?,NULL,NULL,7)",
               (tid, "old", '["read"]', hashlib.sha256(secret.encode()).hexdigest(), T0.isoformat(), (T0 + timedelta(days=30)).isoformat()))
    db.execute("INSERT INTO audit (at, token_id, name, event, detail, ok) VALUES (?,?,?,?,?,1)", (T0.isoformat(), tid, "old", "create", "legacy row"))
    db.commit()
    db.close()
    st = A.AuthStore(path, Clk())
    (info,) = st.list()
    assert info.id == tid and info.call_count == 7 and [r.detail for r in st.audit()] == ["legacy row"]
    assert st.verify(f"rg_{tid}_{secret}", "read").name == "old"       # the old secret still works
    st.rotate("old", grace=timedelta(hours=1))
    st.close()
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
    raw.close()
    A.AuthStore(path, Clk()).close()                                    # a second open is a no-op, not a crash


def test_the_upgrade_is_one_transaction_a_failure_leaves_version_1(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / "secrets" / "api-auth.db"
    path.parent.mkdir()
    db = sqlite3.connect(path)
    db.executescript("""
CREATE TABLE tokens (id TEXT PRIMARY KEY, name TEXT NOT NULL, scopes TEXT NOT NULL, secret_hash TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, last_used_at TEXT, call_count INTEGER NOT NULL DEFAULT 0);
PRAGMA user_version = 1;""")
    db.commit()
    db.close()
    monkeypatch.setattr(A, "UPGRADE_1_TO_2", ["ALTER TABLE tokens ADD COLUMN prev_hash TEXT", "ALTER TABLE nosuchtable ADD COLUMN x TEXT"])
    with pytest.raises(sqlite3.OperationalError):
        A.AuthStore(path, Clk())
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
    assert "prev_hash" not in [r[1] for r in raw.execute("PRAGMA table_info(tokens)")]      # the first ALTER was rolled back too
    raw.close()


def test_repeated_rotations_never_grow_the_lifetime(store):
    tid, _ = store.create("r", ttl="90d")
    for day in (10, 20, 30, 40):
        store.clock.t = T0 + timedelta(days=day)
        store.rotate("r")
        assert store.list()[0].expires_at == store.clock.t + timedelta(days=90) and store.list()[0].expires_at - store.clock.t <= A.MAX_TTL


def test_rotate_refuses_an_expired_token_and_a_grace_never_outlives_the_old_expiry(store):
    _, old = store.create("short", ttl="1d")
    store.clock.t = T0 + timedelta(days=30)
    with pytest.raises(A.AuthError, match="expired"):
        store.rotate("short", grace=timedelta(hours=1))
    with pytest.raises(A.AuthError, match="invalid token|expired"):
        store.verify(old, "read")
    assert any(r.event == "rotate" and not r.ok for r in store.audit())
    store.clock.t = T0 + timedelta(days=30)
    _, old2 = store.create("live", ttl="1h")
    store.clock.t += timedelta(minutes=55)
    store.rotate("live", grace=timedelta(days=1))
    store.clock.t += timedelta(minutes=10)                              # the old secret's own expiry has passed
    with pytest.raises(A.AuthError, match="invalid token"):
        store.verify(old2, "read")


def test_a_bad_grace_text_is_refused_and_audited(store):
    store.create("r", ttl="1d")
    for bad in ("", "x", "-1h", "0h"):
        with pytest.raises(A.AuthError):
            store.rotate("r", grace=bad)
    assert sum(1 for r in store.audit() if r.event == "rotate" and not r.ok) == 4


def test_no_secret_reaches_the_tokens_table_or_the_file_in_clear(store, tmp_path):
    _, old = store.create("r", ttl="10d")
    _, new = store.rotate("r", grace=timedelta(hours=1))
    raw = (tmp_path / "secrets" / "api-auth.db").read_bytes().decode("latin-1")
    for tok in (old, new):
        assert tok.rsplit("_", 1)[1] not in raw
    assert all(tok.rsplit("_", 1)[1] not in (r.detail or "") for tok in (old, new) for r in store.audit())


def test_create_delivery_failure_rolls_the_token_back(store):
    def boom(token):
        raise OSError("disk full")
    with pytest.raises(OSError):
        store.create("r", ttl="1d", deliver=boom)
    assert store.list() == []
    store.create("r", ttl="1d")                                         # the name is free


def test_create_delivers_the_token_before_it_commits(store):
    seen = []
    tid, token = store.create("r", ttl="1d", deliver=seen.append)
    assert seen == [token] and store.list()[0].id == tid
