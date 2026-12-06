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
    tid, token = store.create("desk-reader", scopes=("read",))
    assert token.startswith(f"rg_{tid}_") and store.verify(token, "read").name == "desk-reader"
    assert stat.S_IMODE(os.stat(tmp_path / "secrets" / "api-auth.db").st_mode) == 0o600
    secret = token.rsplit("_", 1)[1]
    assert secret not in (tmp_path / "secrets" / "api-auth.db").read_bytes().decode("latin-1")     # only a hash is stored


def test_only_the_read_scope_exists_and_a_wrong_scope_is_refused(store):
    with pytest.raises(A.AuthError, match="scope"):
        store.create("w", scopes=("write",))
    _, token = store.create("r", scopes=("read",))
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
        store.create("Bad Name")
    store.create("dup")
    with pytest.raises(A.AuthError, match="active token"):
        store.create("dup")


def test_audit_never_holds_a_secret(store):
    _, token = store.create("r")
    secret = token.rsplit("_", 1)[1]
    with pytest.raises(A.AuthError):
        store.verify("rg_" + token.split("_")[1] + "_" + "f" * 64, "read")
    store.verify(token, "read")
    assert all(secret not in (r.detail or "") and "f" * 64 not in (r.detail or "") for r in store.audit())
