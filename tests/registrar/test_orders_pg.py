"""Real fills in Postgres (migration 0024): linked to a lineage and the
version relied on, append-only by privilege and trigger, voided by
append, exit quantity bounded by the open quantity."""
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from psycopg import errors

from conftest import connect
from registrar import clock
from registrar import orders as O
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, dumps, row, seal

pytestmark = pytest.mark.postgres
NOW = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
AT = "2026-11-12T14:35:00Z"
TABLES = ["real_fills", "real_fill_voids"]


@pytest.fixture
def inst(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(i) for i in range(1, 16)], inst)),
               home=temp_home)
    return inst


def rep(pg, **kw):
    args = dict(kind="entry", side="buy", qty="10", price="121.40", at=AT)
    args.update(kw)
    with clock.frozen(NOW):
        return O.report(pg["APP"], **args)


def version_hash(pg, inst, thesis, version):
    with connect(pg["RO"]) as c:
        return c.execute(
            "SELECT v.content_hash FROM registrar.thesis_versions v JOIN "
            "registrar.lineages l ON l.id = v.lineage_id WHERE "
            "l.instance_id = %s AND l.source_thesis_id = %s AND "
            "v.version = %s", (inst, thesis, version)).fetchone()[0]


def test_default_version_is_the_representative(pg, inst):
    r = rep(pg, thesis=f"{inst}:1")
    assert r["version"] == 2                       # approved by Counsel
    assert r["relied_content_hash"] == version_hash(pg, inst, 1, 2)
    r1 = rep(pg, thesis=str(r["lineage_id"]), version=1, qty="1")
    assert r1["version"] == 1
    assert r1["relied_content_hash"] == version_hash(pg, inst, 1, 1)


def test_exit_bounded_and_replay_refused(pg, inst):
    ref = f"{inst}:1"
    rep(pg, thesis=ref)
    with pytest.raises(O.OrderError, match="already reports this"):
        rep(pg, thesis=ref)
    with pytest.raises(O.OrderError, match="exceeds the open quantity 10"):
        rep(pg, thesis=ref, kind="exit", side="sell", qty="11",
            at="2026-11-17T15:00:00Z")
    rep(pg, thesis=ref, kind="exit", side="sell", qty="10", price="205",
        at="2026-11-17T15:00:00Z")
    with pytest.raises(O.OrderError, match="open quantity 0"):
        rep(pg, thesis=ref, kind="exit", side="sell", qty="1",
            at="2026-11-18T15:00:00Z")


def test_short_thesis_sides(pg, inst):
    ref = f"{inst}:2"                              # AAPL short
    with pytest.raises(O.OrderError, match="is a sell, not a buy"):
        rep(pg, thesis=ref)
    rep(pg, thesis=ref, side="sell", price="210")


def test_void_by_append(pg, inst):
    ref = f"{inst}:1"
    r = rep(pg, thesis=ref)
    O.void(pg["APP"], r["id"], "typo in price")
    with pytest.raises(O.OrderError, match="already voided"):
        O.void(pg["APP"], r["id"], "again")
    with pytest.raises(O.OrderError, match="no fill"):
        O.void(pg["APP"], 10 ** 12, "nothing")
    with pytest.raises(O.OrderError, match="open quantity 0"):
        rep(pg, thesis=ref, kind="exit", side="sell", qty="1")
    rep(pg, thesis=ref, price="121.45")            # the corrected fact
    rows = O.listing(pg["APP"], ref)
    assert [x["void_reason"] for x in rows] == ["typo in price", None]
    with connect(pg["RO"]) as c:
        n = c.execute("SELECT count(*) FROM registrar.active_real_fills "
                      "WHERE lineage_id = %s",
                      (r["lineage_id"],)).fetchone()[0]
    assert n == 1


def test_unknown_thesis_refused(pg, inst):
    for ref in ("999999999", f"{inst}:99", "nonsense"):
        with pytest.raises(O.OrderError):
            rep(pg, thesis=ref)


@pytest.mark.parametrize("table", TABLES)
def test_app_cannot_change_rows(pg, inst, table):
    rep(pg, thesis=f"{inst}:1")
    with connect(pg["APP"]) as c:
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            assert not c.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                (f"registrar.{table}", priv)).fetchone()[0]
        for sql in (f"UPDATE registrar.{table} SET os_user = 'x'",
                    f"DELETE FROM registrar.{table}",
                    f"TRUNCATE registrar.{table} CASCADE"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)


@pytest.mark.parametrize("table", TABLES)
def test_triggers_refuse_even_the_owner(pg, inst, table):
    r = rep(pg, thesis=f"{inst}:1")
    O.void(pg["APP"], r["id"], "test")
    with connect(pg["OWNER"]) as c:
        with pytest.raises(psycopg.errors.RaiseException,
                           match="append-only"):
            c.execute(f"UPDATE registrar.{table} SET os_user = 'x'")
        with pytest.raises(psycopg.errors.RaiseException,
                           match="append-only"):
            c.execute(f"DELETE FROM registrar.{table}")


def test_ro_cannot_write_and_link_trigger_holds(pg, inst):
    r = rep(pg, thesis=f"{inst}:1")
    with connect(pg["RO"]) as c:
        with pytest.raises(errors.InsufficientPrivilege):
            c.execute("INSERT INTO registrar.real_fill_voids "
                      "(real_fill_id, reason) VALUES (%s, 'x')", (r["id"],))
    with connect(pg["APP"]) as c:
        with pytest.raises(psycopg.errors.RaiseException,
                           match="is not a version of lineage"):
            c.execute(
                "INSERT INTO registrar.real_fills (lineage_id, version_id, "
                "relied_content_hash, kind, side, quantity, price, "
                "filled_at) SELECT lineage_id, version_id, %s, 'entry', "
                "'buy', 1, 1, now() FROM registrar.real_fills WHERE id = %s",
                ("0" * 64, r["id"]))
        with pytest.raises(errors.CheckViolation):
            c.execute(
                "INSERT INTO registrar.real_fills (lineage_id, version_id, "
                "relied_content_hash, kind, side, quantity, price, "
                "filled_at) SELECT lineage_id, version_id, "
                "relied_content_hash, 'entry', 'buy', 0, 1, now() FROM "
                "registrar.real_fills WHERE id = %s", (r["id"],))


def test_cli_report_list_void(pg, inst, capsys, monkeypatch):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setattr("registrar.cli._stdin_is_tty", lambda: True)
    ref = f"{inst}:1"
    with clock.frozen(NOW):
        assert main(["order", "report", "--thesis", ref, "--kind", "entry",
                     "--side", "buy", "--qty", "10", "--price", "121.40",
                     "--at", AT, "--fees", "1", "--broker", "IBKR"]) == 0
        out = capsys.readouterr().out
        assert "recorded" in out and "version 2" in out
        fid = int(out.split()[1])
        assert main(["order", "report", "--thesis", ref, "--kind", "entry",
                     "--side", "sell", "--qty", "1", "--price", "1",
                     "--at", AT]) == 1
        assert "is a buy, not a sell" in capsys.readouterr().out
    assert main(["order", "void", str(fid), "--reason", "typo"]) == 0
    capsys.readouterr()
    assert main(["order", "list", "--thesis", ref]) == 0
    out = capsys.readouterr().out
    assert f"fill {fid}" in out and "VOIDED: typo" in out
    with connect(pg["RO"]) as c:
        argv = c.execute("SELECT argv FROM registrar.real_fills WHERE "
                         "id = %s", (fid,)).fetchone()[0]
    assert argv[:2] == ["order", "report"]


def test_void_entry_with_active_exit_refused(pg, inst):
    ref = f"{inst}:1"
    e = rep(pg, thesis=ref)
    x = rep(pg, thesis=ref, kind="exit", side="sell", qty="4", price="205",
            at="2026-11-17T15:00:00Z")
    with pytest.raises(O.OrderError, match="open quantity"):
        O.void(pg["APP"], e["id"], "wrong entry")
    O.void(pg["APP"], x["id"], "exit first")        # voiding an exit is fine
    O.void(pg["APP"], e["id"], "now the entry")


def test_exit_defaults_to_the_entry_version(pg, inst):
    ref = f"{inst}:1"
    e = rep(pg, thesis=ref, version=1)              # not the representative
    assert e["version"] == 1
    x = rep(pg, thesis=ref, kind="exit", side="sell", qty="4", price="205",
            at="2026-11-17T15:00:00Z")
    assert x["version"] == 1 and x["relied_content_hash"] == \
        e["relied_content_hash"]


def test_before_frozen_error_hints_at_version(pg, inst):
    with connect(pg["RO"]) as c:
        fz = c.execute(
            "SELECT v.version, v.frozen_at FROM registrar.thesis_versions v "
            "JOIN registrar.lineages l ON l.id = v.lineage_id WHERE "
            "l.instance_id = %s AND l.source_thesis_id = 1 "
            "ORDER BY v.version", (inst,)).fetchall()
    assert len(fz) >= 2 and fz[0][1] < fz[1][1]
    at = fz[0][1].astimezone(timezone.utc).isoformat()
    with clock.frozen(NOW), pytest.raises(O.OrderError,
                                          match=r"--version N.*1") as ei:
        O.report(pg["APP"], thesis=f"{inst}:1", kind="entry", side="buy",
                 qty="1", price="1", at=at)
    assert "before the version was frozen" in str(ei.value)
