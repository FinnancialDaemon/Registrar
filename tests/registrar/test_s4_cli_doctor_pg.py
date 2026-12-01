"""CLI (`filing ingest --from`, `rules`, `track`, `label`, `thesis list`, `filing status`) and the extended doctor."""
import json
import uuid
from datetime import datetime, timezone

import pytest

from conftest import connect
from registrar import clock, doctor
from registrar.cli import main
from s4_helpers import CLOCK_INGEST, FakePrices, dumps, full, market, row, seal

pytestmark = pytest.mark.postgres
GOOD = {"slippage_bps": 5, "commission_per_order": 1, "notional": 1000, "track_sessions": [1, 5], "adjustment": "as_traded", "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}


@pytest.fixture
def env(pg, monkeypatch):
    from s4_helpers import add_rules
    add_rules(pg["APP"])      # S6: provenance rule stated explicitly (off)
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["RO"])
    return pg


def q(pg, sql, *a):
    with connect(pg["RO"]) as c:
        return c.execute(sql, a).fetchall()


def test_ingest_from_directory_takes_every_json_in_order(env, tmp_path, capsys):
    d = tmp_path / "in"; d.mkdir()
    i1, i2 = "an-" + uuid.uuid4().hex, "an-" + uuid.uuid4().hex
    (d / "a.json").write_bytes(dumps(seal(full()["pending"], i1)))
    (d / "b.json").write_bytes(dumps(seal([row(1), row(2)], i2)))
    (d / "notes.txt").write_text("ignored")
    out = tmp_path / "receipts"; out.mkdir()
    with clock.frozen(CLOCK_INGEST):
        assert main(["filing", "ingest", "--from", str(d), "--receipts-out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == ["a.receipts.json", "b.receipts.json"]
    assert json.loads((out / "b.receipts.json").read_text())["source"] == i2
    assert len(json.loads((out / "a.receipts.json").read_text())["receipts"]) == 15


def test_directory_with_a_tampered_bundle_refuses_that_bundle_only_and_exits_1(env, tmp_path, capsys):
    d = tmp_path / "in"; d.mkdir()
    good, bad = "an-" + uuid.uuid4().hex, "an-" + uuid.uuid4().hex
    (d / "a.json").write_bytes(dumps(seal([row(1)], good)))
    b = seal([row(1)], bad); b["envelope"]["count"] = 5
    (d / "b.json").write_bytes(dumps(b))
    with clock.frozen(CLOCK_INGEST):
        assert main(["filing", "ingest", "--from", str(d)]) == 1
    assert q(env, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", good)[0][0] == 1
    assert q(env, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", bad)[0][0] == 0
    assert "count" in capsys.readouterr().out


def test_rules_add_and_show(env, tmp_path, capsys):
    f = tmp_path / "rules.json"; f.write_text(json.dumps({**GOOD, "note_ignored": 1}))
    assert main(["rules", "add", "--from", str(f)]) == 1                       # unknown key refused
    f.write_text(json.dumps(GOOD))
    assert main(["rules", "add", "--from", str(f), "--note", "example, not a recommendation"]) == 0
    capsys.readouterr()
    assert main(["rules", "show"]) == 0
    out = capsys.readouterr().out
    assert "slippage_bps" in out and "example, not a recommendation" in out


def test_track_and_label_commands(env, tmp_path, capsys, temp_home):
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        from registrar.filing import ingest
        ingest(env["APP"], dumps(seal(full()["pending"], inst)), home=temp_home)
    f = tmp_path / "rules.json"; f.write_text(json.dumps(GOOD))
    assert main(["rules", "add", "--from", str(f)]) == 0
    with clock.frozen(datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)):
        assert main(["track", "--instance", inst], source=FakePrices(market())) == 0
        assert main(["label", "--instance", inst]) == 0
    assert q(env, "SELECT count(*) FROM registrar.job_runs WHERE detail->>'instance_id'=%s", inst)[0][0] == 2
    out = capsys.readouterr().out
    assert "written" in out


def test_track_without_a_price_source_fails_clearly(env, capsys, monkeypatch):
    monkeypatch.setenv("DATAFEEDER_TOKEN_FILE", "/nonexistent/datafeeder.token")
    assert main(["track"]) == 1
    assert "token file" in capsys.readouterr().out


def test_thesis_list_filters_by_origin(env, temp_home, capsys):
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        from registrar.filing import ingest
        ingest(env["APP"], dumps(seal(full()["pending"], inst)), home=temp_home)
    assert main(["thesis", "list", "--instance", inst, "--origin", "user"]) == 0
    out = capsys.readouterr().out
    assert "AAPL" in out and "NVDA" not in out
    assert main(["thesis", "list", "--instance", inst, "--origin", "analyst"]) == 0
    assert "NVDA" in capsys.readouterr().out


def test_filing_status_lists_held(env, temp_home, capsys):
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        from registrar.filing import ingest
        ingest(env["APP"], dumps(seal([row(3)], inst)), home=temp_home)
    assert main(["filing", "status", "--instance", inst]) == 0
    out = capsys.readouterr().out
    assert "held" in out and "3" in out


# ---------------------------------------------------------------------------------------------------- doctor
def test_doctor_ok_and_reports_new_checks(env, temp_home):
    res = {r.name: r for r in doctor.run()}
    assert not [r for r in res.values() if r.status == "FAIL"]
    for name in ("sim orders", "quote-free", "filing archive", "lineages"):
        assert name in res, sorted(res)


def test_doctor_warns_when_an_archive_file_is_missing(env, temp_home):
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        from registrar.filing import ingest
        r = ingest(env["APP"], dumps(seal([row(1)], inst)), home=temp_home)
    r.archive.unlink()
    res = {x.name: x for x in doctor.run()}
    assert res["filing archive"].status == "WARN" and "missing" in res["filing archive"].detail


def test_doctor_fails_if_app_could_update_a_new_table(env):
    import psycopg
    with psycopg.connect(env["OWNER"], autocommit=True) as o:
        o.execute("GRANT UPDATE ON registrar.tracking TO registrar_app")
        try:
            res = doctor.run()
        finally:
            o.execute("REVOKE UPDATE ON registrar.tracking FROM registrar_app")
    assert any(r.status == "FAIL" and r.name == "append-only" for r in res)


def test_doctor_fails_without_the_sim_order_of_a_version(env):
    """Safety claim 'every filed version is shadow-tracked': a version without a simulated order must fail the check.
    The bad rows are inserted inside a transaction that is rolled back (the tables are append-only)."""
    import psycopg
    from registrar.doctor import check_sim_orders
    with psycopg.connect(env["APP"]) as c:
        fid = c.execute("INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, payload) VALUES (%s, 1, %s, '{}') RETURNING id",
                        ("an-" + uuid.uuid4().hex, "ab" * 32)).fetchone()[0]
        lid = c.execute("INSERT INTO registrar.lineages (instance_id, source_thesis_id, subject, origin, first_filing_id) VALUES ('x', 1, 'X', 'analyst', %s) RETURNING id", (fid,)).fetchone()[0]
        c.execute("INSERT INTO registrar.thesis_versions (lineage_id, version, filing_id, frozen_at, as_of, content_hash, subject, instrument, direction, benchmark, "
                  "horizon_sessions, success_json, plan_json, content_json, shadow_track_sent, client_received_at, lag_seconds) "
                  "VALUES (%s, 1, %s, now(), now(), %s, 'X', 'stock', 'long', 'SPY', 5, '{}', '{}', '{}', true, now(), 0)", (lid, fid, "cd" * 32))
        assert check_sim_orders(c).status == "FAIL"
        c.rollback()
    with psycopg.connect(env["APP"]) as c:
        assert check_sim_orders(c).status == "OK"
