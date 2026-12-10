"""`registrar --plane hub token create|list|revoke|rotate|audit`, aligned with the feeders: --ttl required (no default, at most 90 days),
--file writes the token mode 600 and prints only the path, rotate with an optional grace of at most one day, audit. No PostgreSQL needed."""
import os
import stat

import pytest

from registrar import hub_auth
from registrar.cli import main

pytestmark = pytest.mark.unit


@pytest.fixture()
def run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("REGISTRAR_HOME", str(tmp_path / "home"))

    def f(*args):
        capsys.readouterr()
        code = main(["--plane", "hub", "token", *args])
        out = capsys.readouterr()
        return code, out.out + out.err
    return f


def tokens_in(text):
    return [w for w in text.split() if w.startswith("rg_")]


def test_create_without_ttl_is_a_usage_error_and_creates_nothing(run, tmp_path):
    code, out = run("create", "reader")
    assert code == 2 and "ttl" in out and not tokens_in(out)
    assert run("list")[1].strip() == ""


def test_create_over_90_days_is_refused(run):
    code, out = run("create", "reader", "--ttl", "91d")
    assert code == 1 and "ttl too long" in out and not tokens_in(out)
    assert run("create", "reader", "--ttl", "90d")[0] == 0


def test_create_prints_the_token_once_like_the_feeders(run):
    code, out = run("create", "reader", "--ttl", "30d")
    assert code == 0 and len(tokens_in(out)) == 1
    assert tokens_in(run("list")[1]) == [] and "reader" in run("list")[1]


def test_create_with_file_writes_mode_600_and_prints_only_the_path(run, tmp_path):
    path = tmp_path / "out" / "hub.token"
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(path))
    assert code == 0 and str(path) in out and not tokens_in(out)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    token = path.read_text().strip()
    assert token.startswith("rg_") and token not in out
    assert token.rsplit("_", 1)[1] not in out


def test_create_with_file_never_overwrites_and_creates_no_token(run, tmp_path):
    path = tmp_path / "hub.token"
    path.write_text("keep")
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(path))
    assert code == 1 and "already exists" in out and path.read_text() == "keep"
    assert run("create", "reader", "--ttl", "7d")[0] == 0           # the name is still free: nothing was created


def test_an_unwritable_file_revokes_the_new_token(run, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(blocker / "sub" / "t"))
    assert code == 1 and "no token was created" in out and not tokens_in(out)
    assert run("list")[1].strip() == ""                                  # nothing was committed, not even a revoked row
    assert run("create", "reader", "--ttl", "7d")[0] == 0


def test_rotate_prints_a_new_token_and_the_old_one_dies_unless_graced(run, tmp_path, monkeypatch):
    path = tmp_path / "hub.token"
    run("create", "reader", "--ttl", "7d", "--file", str(path))
    old = path.read_text().strip()
    code, out = run("rotate", "reader")
    new = tokens_in(out)
    assert code == 0 and len(new) == 1 and new[0] != old and new[0].split("_")[1] == old.split("_")[1]
    store = hub_auth.AuthStore(tmp_path / "home" / "secrets" / "api-auth.db", __import__("registrar").clock)
    try:
        with pytest.raises(hub_auth.AuthError):
            store.verify(old, "read")
        store.verify(new[0], "read")
        code, out = run("rotate", "reader", "--grace", "1h")
        assert code == 0
        newer = tokens_in(out)[0]
        store.verify(new[0], "read")
        store.verify(newer, "read")
    finally:
        store.close()


def test_rotate_grace_over_one_day_is_refused(run):
    run("create", "reader", "--ttl", "7d")
    code, out = run("rotate", "reader", "--grace", "25h")
    assert code == 1 and "grace too long" in out and not tokens_in(out)
    assert run("rotate", "nobody")[0] == 1


def test_audit_lists_events_and_never_a_secret(run, tmp_path):
    path = tmp_path / "t"
    run("create", "reader", "--ttl", "7d", "--file", str(path))
    run("create", "bad", "--ttl", "365d")
    rc, rout = run("rotate", "reader")
    assert rc == 0
    new_secret = tokens_in(rout)[0].rsplit("_", 1)[1]
    code, out = run("audit")
    assert new_secret not in out and code == 0 and "create" in out and "rotate" in out and "DENY" in out
    assert path.read_text().strip().rsplit("_", 1)[1] not in out


def test_an_empty_file_argument_never_prints_the_token(run):
    code, out = run("create", "reader", "--ttl", "7d", "--file", "")
    assert code != 0 and not tokens_in(out)
    assert run("list")[1].strip() == ""


def test_a_failed_write_leaves_no_partial_file_and_no_token(run, tmp_path, monkeypatch):
    from registrar import cli
    path = tmp_path / "hub.token"

    def short_write(p, token, created):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created.append(p)
        os.close(fd)
        raise OSError("disk full")
    monkeypatch.setattr(cli, "_write_token_file", short_write)
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(path))
    assert code == 1 and not tokens_in(out) and not path.exists()
    assert run("list")[1].strip() == ""


def test_a_symlinked_parent_directory_is_refused(run, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(link / "hub.token"))
    assert code == 1 and "symlink" in out and not tokens_in(out) and not (real / "hub.token").exists()
    assert run("list")[1].strip() == ""


def test_a_symlink_as_the_file_is_refused(run, tmp_path):
    target = tmp_path / "elsewhere"
    link = tmp_path / "hub.token"
    link.symlink_to(target)
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(link))
    assert code == 1 and not target.exists() and not tokens_in(out)


def test_bad_or_empty_grace_is_refused_audited_and_the_old_token_stays_valid(run, tmp_path):
    path = tmp_path / "t"
    run("create", "reader", "--ttl", "7d", "--file", str(path))
    for bad in ("", "x", "25h"):
        code, out = run("rotate", "reader", "--grace", bad)
        assert code == 1 and not tokens_in(out)
    store = hub_auth.AuthStore(tmp_path / "home" / "secrets" / "api-auth.db", __import__("registrar").clock)
    try:
        store.verify(path.read_text().strip(), "read")                   # never rotated
        assert sum(1 for r in store.audit() if r.event == "rotate" and not r.ok) == 3
    finally:
        store.close()


# ---- v2.1 convention: `rotate NAME --grace D --file PATH` and `audit --user NAME --json` ----

def _store(tmp_path):
    return hub_auth.AuthStore(tmp_path / "home" / "secrets" / "api-auth.db", __import__("registrar").clock)


def test_rotate_with_file_writes_the_secret_only_to_the_file(run, tmp_path):
    src = tmp_path / "first"
    run("create", "reader", "--ttl", "7d", "--file", str(src))
    old = src.read_text().strip()
    out_path = tmp_path / "out" / "rotated.token"
    code, out = run("rotate", "reader", "--grace", "1h", "--file", str(out_path))
    new = out_path.read_text().strip()
    assert code == 0 and str(out_path) in out and not tokens_in(out) and new.rsplit("_", 1)[1] not in out
    assert stat.S_IMODE(os.stat(out_path).st_mode) == 0o600 and new != old and new.split("_")[1] == old.split("_")[1]
    st = _store(tmp_path)
    try:
        st.verify(new, "read")
        st.verify(old, "read")                                           # inside the grace
    finally:
        st.close()


def test_rotate_with_file_never_overwrites_and_rotates_nothing(run, tmp_path):
    src, existing = tmp_path / "first", tmp_path / "exists"
    run("create", "reader", "--ttl", "7d", "--file", str(src))
    existing.write_text("keep")
    code, out = run("rotate", "reader", "--file", str(existing))
    assert code == 1 and "already exists" in out and existing.read_text() == "keep"
    st = _store(tmp_path)
    try:
        st.verify(src.read_text().strip(), "read")                       # still the live secret
        assert not any(r.event == "rotate" and r.ok for r in st.audit())
    finally:
        st.close()


def test_rotate_with_empty_file_symlink_parent_or_symlink_file_is_refused(run, tmp_path):
    src = tmp_path / "first"
    run("create", "reader", "--ttl", "7d", "--file", str(src))
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    (tmp_path / "flink").symlink_to(tmp_path / "elsewhere")
    for bad in ("", str(tmp_path / "link" / "t"), str(tmp_path / "flink")):
        code, out = run("rotate", "reader", "--file", bad)
        assert code != 0 and not tokens_in(out)
    assert not (real / "t").exists() and not (tmp_path / "elsewhere").exists()
    st = _store(tmp_path)
    try:
        st.verify(src.read_text().strip(), "read")
    finally:
        st.close()


def test_a_failed_file_write_commits_no_rotation(run, tmp_path, monkeypatch):
    from registrar import cli
    src, dest = tmp_path / "first", tmp_path / "dest"
    run("create", "reader", "--ttl", "7d", "--file", str(src))

    def boom(p, token, created):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created.append(p)
        os.close(fd)
        raise OSError("disk full")
    monkeypatch.setattr(cli, "_write_token_file", boom)
    code, out = run("rotate", "reader", "--file", str(dest))
    assert code == 1 and not tokens_in(out) and not dest.exists()
    st = _store(tmp_path)
    try:
        st.verify(src.read_text().strip(), "read")                       # the old secret is still the live one
        assert not any(r.event == "rotate" and r.ok for r in st.audit())
    finally:
        st.close()


def test_rotate_with_file_keeps_the_grace_rules(run, tmp_path):
    run("create", "reader", "--ttl", "7d")
    dest = tmp_path / "dest"
    code, out = run("rotate", "reader", "--grace", "25h", "--file", str(dest))
    assert code == 1 and "grace too long" in out and not dest.exists()


def test_audit_user_json_lists_that_users_tokens_and_no_secret(run, tmp_path):
    import json
    run("create", "alice.hub", "--ttl", "7d", "--file", str(tmp_path / "a"))
    run("create", "bob.hub", "--ttl", "7d")
    secret = (tmp_path / "a").read_text().strip().rsplit("_", 1)[1]
    code, out = run("audit", "--user", "alice", "--json")
    rows = json.loads(out)
    assert code == 0 and [r["name"] for r in rows] == ["alice.hub"]
    r = rows[0]
    assert set(r) == {"name", "status", "expires_at", "calls", "last_used_at"} and r["status"] == "active" and r["calls"] == 0
    assert r["last_used_at"] is None and secret not in out and "secret" not in out and "hash" not in out
    assert json.loads(run("audit", "--user", "nobody", "--json")[1]) == []


def test_audit_user_json_shows_revoked_and_rejects_a_bad_user_name(run):
    import json
    run("create", "alice.hub", "--ttl", "7d")
    run("revoke", "alice.hub")
    assert json.loads(run("audit", "--user", "alice", "--json")[1])[0]["status"] == "revoked"
    for bad in ("Alice", "1a", "a" * 25, "a.b", ""):
        code, out = run("audit", "--user", bad, "--json")
        assert code != 0, bad


def test_audit_user_and_json_go_together(run):
    assert run("audit", "--json")[0] == 2 and run("audit", "--user", "alice")[0] == 2


def test_plain_audit_still_works_after_the_new_flags(run):
    run("create", "reader", "--ttl", "7d")
    code, out = run("audit")
    assert code == 0 and "create" in out


def test_a_failed_write_never_removes_a_file_this_call_did_not_create(run, tmp_path, monkeypatch):
    from registrar import cli
    dest = tmp_path / "dest"

    def lost_race(p, token, created):          # someone else made the file first: our O_EXCL open failed, nothing was created by us
        dest.write_text("theirs")
        raise FileExistsError("race")
    monkeypatch.setattr(cli, "_write_token_file", lost_race)
    code, out = run("create", "reader", "--ttl", "7d", "--file", str(dest))
    assert code == 1 and dest.read_text() == "theirs" and not tokens_in(out)
    assert run("list")[1].strip() == ""


@pytest.mark.parametrize("op", ["create", "rotate"])
def test_a_failure_after_delivery_removes_the_file_for_any_exception(run, tmp_path, monkeypatch, op):
    dest = tmp_path / "dest"
    run("create", "reader", "--ttl", "7d")
    name = "other" if op == "create" else "reader"
    real = getattr(hub_auth.AuthStore, op)

    def commit_fails(self, *a, **kw):
        real(self, *a, **kw)
        raise RuntimeError("commit failed")
    monkeypatch.setattr(hub_auth.AuthStore, op, commit_fails)
    args = [op, name, "--file", str(dest)] + (["--ttl", "7d"] if op == "create" else [])
    code, out = run(*args)
    assert code != 0 and not tokens_in(out)         # main reports an unexpected error as a failure
    assert not dest.exists()


def test_the_token_file_is_fsynced_before_commit(run, tmp_path, monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    assert run("create", "reader", "--ttl", "7d", "--file", str(tmp_path / "t"))[0] == 0
    assert calls


@pytest.mark.parametrize("op", ["create", "rotate"])
def test_a_symlinked_ancestor_or_a_dotdot_path_is_refused(run, tmp_path, op):
    run("create", "reader", "--ttl", "7d")
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    extra = ["--ttl", "7d"] if op == "create" else []
    name = "other" if op == "create" else "reader"
    for bad in (tmp_path / "link" / "sub" / "t", tmp_path / "link" / "new" / "t", tmp_path / "real" / "sub" / ".." / "t"):
        code, out = run(op, name, "--file", str(bad), *extra)
        assert code == 1 and not tokens_in(out), bad
    assert not (real / "sub" / "t").exists() and not (real / "t").exists() and not (real / "new").exists()


def test_every_newly_created_parent_directory_is_0700(run, tmp_path):
    path = tmp_path / "a" / "b" / "c" / "t"
    old = os.umask(0)
    try:
        assert run("create", "reader", "--ttl", "7d", "--file", str(path))[0] == 0
    finally:
        os.umask(old)
    for d in (path.parent, path.parent.parent, path.parent.parent.parent):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, d


def test_audit_user_matches_the_name_or_name_dot_anything(run):
    import json
    for n in ("alice.registrar", "alice.hub", "alice", "alice2.hub", "malice.hub", "bob.registrar"):
        assert run("create", n, "--ttl", "7d")[0] == 0
    rows = json.loads(run("audit", "--user", "alice", "--json")[1])
    assert sorted(r["name"] for r in rows) == ["alice", "alice.hub", "alice.registrar"]
    assert set(rows[0]) == {"name", "status", "expires_at", "calls", "last_used_at"}
