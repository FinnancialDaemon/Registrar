"""Filing ingest on real Postgres as registrar_app (skipped without the test DB; a skip does not verify)."""
import copy
import json
import re
import stat
import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from conftest import connect
from registrar import clock
from registrar.bundle import BundleRefused
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, canon, dumps, full, reseal_row, row, rows, seal, sha

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
def _provenance_rule(pg):
    """S6: a frozen thesis needs a stored provenance rule; these tests are not about it, so they state it explicitly (off)."""
    add_rules(pg["APP"])


def new_instance():
    return "an-" + uuid.uuid4().hex


def bundle_for(*ids, inst=None, mutate=None):
    rs = [row(i) for i in ids] if ids else full()["pending"]
    if mutate:
        mutate(rs)
    inst = inst or new_instance()
    return seal(rs, inst), inst


def run(pg, bundle, home, at=CLOCK_INGEST):
    with clock.frozen(at):
        return ingest(pg["APP"], dumps(bundle), home=home)


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


def nothing_written(pg, inst):
    assert q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0] == 0
    assert q(pg, "SELECT count(*) FROM registrar.lineages WHERE instance_id=%s", inst)[0][0] == 0


def test_full_bundle_applies_everything(pg, temp_home):
    b, inst = bundle_for()
    r = run(pg, b, temp_home)
    assert len(r.applied) == 15 and not r.held and not r.duplicate
    assert q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s AND status='applied'", inst)[0][0] == 15
    # 3 lineages worth of ids, but thesis 3 was never frozen: 2 lineages, 3 versions, one pending sim order each
    assert q(pg, "SELECT count(*) FROM registrar.lineages WHERE instance_id=%s", inst)[0][0] == 2
    assert q(pg, "SELECT l.source_thesis_id, v.version FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id "
                 "WHERE l.instance_id=%s ORDER BY 1,2", inst) == [(1, 1), (1, 2), (2, 1)]
    assert q(pg, "SELECT count(*) FROM registrar.sim_orders s JOIN registrar.thesis_versions v ON v.id=s.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0] == 3
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.thesis_versions v ON v.id=c.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0] == 3
    assert q(pg, "SELECT count(*) FROM registrar.lifecycle WHERE instance_id=%s", inst)[0][0] == 9  # 8 of thesis 1/2 + 1 withdrawn draft


def test_sim_order_side_follows_direction(pg, temp_home):
    b, inst = bundle_for()
    run(pg, b, temp_home)
    sides = q(pg, "SELECT l.source_thesis_id, v.direction, s.side FROM registrar.sim_orders s JOIN registrar.thesis_versions v ON v.id=s.version_id "
                  "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s ORDER BY 1,v.version", inst)
    assert sides == [(1, "long", "buy"), (1, "long", "buy"), (2, "short", "sell")]


def test_receipts_form_and_receipts_file(pg, temp_home):
    b, inst = bundle_for()
    r = run(pg, b, temp_home)
    assert len(r.receipts) == 15
    for rc in r.receipts:
        assert re.fullmatch(rf"rg1:{inst}:{rc['filing_id']}:[0-9a-f]{{12}}", rc["registrar_ref"]) and len(rc["registrar_ref"]) <= 100
    f = r.receipts_file()
    assert f["source"] == inst and f["bundle_sha256"] == b["envelope"]["bundle_sha256"]
    assert f["held"] == [] and f["refused"] == [] and f["duplicate"] == 0
    first = f["receipts"][0]
    assert first["registrar_ref"].endswith(sha(row(1))[:12])
    json.dumps(f)


def test_replay_is_duplicate_with_same_receipt(pg, temp_home):
    b, inst = bundle_for()
    r1 = run(pg, b, temp_home)
    r2 = run(pg, b, temp_home)
    assert len(r2.duplicate) == 15 and not r2.applied
    assert r2.receipts == r1.receipts
    assert q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0] == 15
    assert r2.receipts_file()["duplicate"] == 15


def test_no_quote_in_database_but_in_archive(pg, temp_home):
    b, inst = bundle_for()
    r = run(pg, b, temp_home)
    assert "NVDA cuts outlook" not in json.dumps(q(pg, "SELECT content_json FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst), default=str)
    assert "NVDA cuts outlook" not in json.dumps(q(pg, "SELECT payload FROM registrar.filings WHERE instance_id=%s", inst), default=str)
    assert q(pg, "SELECT count(*) FROM registrar.evidence e JOIN registrar.thesis_versions v ON v.id=e.version_id JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)[0][0] == 6
    arch = temp_home / "filings" / f"{b['envelope']['bundle_sha256']}.json"
    assert arch.is_file() and stat.S_IMODE(arch.stat().st_mode) == 0o600
    assert "NVDA cuts outlook" in arch.read_text()
    assert r.archive == arch


def test_content_hash_and_fields_stored_and_llm_text_labelled_stored(pg, temp_home):
    b, inst = bundle_for()
    run(pg, b, temp_home)
    rec = q(pg, "SELECT v.content_hash, v.subject, v.direction, v.benchmark, v.horizon_sessions, v.plan_json->'stop'->>'type', v.success_json->>'metric', "
                "v.claim, v.shadow_track_sent, v.late_filed, l.origin FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id "
                "WHERE l.instance_id=%s AND l.source_thesis_id=1 AND v.version=2", inst)[0]
    assert rec[0] == row(5)["payload"]["content_hash"] and rec[1:4] == ("NVDA", "long", "SOXX") and rec[4] == 10
    assert rec[5] == "price_below" and rec[6] == "excess_return" and rec[7].startswith("NVDA beats") and rec[8] is True
    assert rec[9] is None and rec[10] == "analyst"      # no rules row sets max_ingest_lag_hours


def test_user_origin_and_edge_assessment(pg, temp_home):
    b, inst = bundle_for()
    run(pg, b, temp_home)
    assert q(pg, "SELECT l.origin, v.edge_assessment, v.trigger_kind, v.trigger_ref FROM registrar.thesis_versions v "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND l.source_thesis_id=2", inst) == [("user", "weak", "idea", "evt-77")]


def test_round_is_the_ordinal_of_the_verdict_in_its_version(pg, temp_home):
    b, inst = bundle_for()
    run(pg, b, temp_home)
    assert q(pg, "SELECT c.round, c.verdict, v.version FROM registrar.counsel_verdicts c JOIN registrar.thesis_versions v ON v.id=c.version_id "
                 "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s AND l.source_thesis_id=1 ORDER BY v.version", inst) \
        == [(1, "require_changes", 1), (1, "approve", 2)]


# ------------------------------------------------------------------------------------------------ tamper: whole bundle
def tamper_content(rs, i, fn, rehash=True):
    r = next(x for x in rs if x["id"] == i)
    fn(r["payload"]["content"])
    if rehash:
        reseal_row(r)


def _incomplete_plan(rs):
    """Drop plan.entry (still required; stop/target are optional for excess_return) from version 1 and keep the later rows that carry its hash honest, so only the plan is wrong."""
    old = next(x for x in rs if x["id"] == 1)["payload"]["content_hash"]
    tamper_content(rs, 1, lambda c: c["plan"].pop("entry"))
    new = next(x for x in rs if x["id"] == 1)["payload"]["content_hash"]
    for x in rs:
        if x["id"] != 1 and x["payload"].get("content_hash") == old:
            x["payload"]["content_hash"] = new


@pytest.mark.parametrize("name,mutate,match", [
    ("hash_mismatch", lambda rs: tamper_content(rs, 1, lambda c: c.update(claim="changed after the fact"), rehash=False), "content_hash"),
    ("analysis_request", lambda rs: tamper_content(rs, 1, lambda c: c.update(trigger={"kind": "analysis_request", "ref": "x"})), "analysis_request"),
    ("evidence_after_as_of", lambda rs: tamper_content(rs, 1, lambda c: c["evidence"][0].update(known_at="2026-11-10T14:30:00Z")), "known_at"),
    ("as_of_after_frozen", lambda rs: tamper_content(rs, 1, lambda c: c.update(as_of="2026-11-10T15:30:00Z")), "as_of"),
    ("no_evidence", lambda rs: tamper_content(rs, 1, lambda c: c.update(evidence=[])), "evidence"),
    ("incomplete_plan", lambda rs: _incomplete_plan(rs), "plan"),
    ("origin_field_differs", lambda rs: rs[0]["payload"].update(origin="user"), "origin"),
    ("bad_direction", lambda rs: tamper_content(rs, 1, lambda c: c.update(direction="sideways")), "direction"),
    ("frozen_in_the_future", lambda rs: rs[0]["payload"].update(frozen_at="2026-12-01T00:00:00Z"), "frozen_at"),
    ("verdict_hash_not_filed_hash", lambda rs: next(x for x in rs if x["id"] == 3)["payload"].update(content_hash="a" * 64), "content_hash"),
    ("verdict_before_freeze", lambda rs: next(x for x in rs if x["id"] == 3)["payload"].update(at="2026-11-10T14:59:00Z"), "before"),
    ("lifecycle_hash_not_filed_hash", lambda rs: next(x for x in rs if x["id"] == 2)["payload"].update(content_hash="b" * 64), "content_hash"),
])
def test_tamper_refuses_whole_bundle_and_writes_nothing(pg, temp_home, name, mutate, match):
    b, inst = bundle_for(1, 2, 3, 4, mutate=mutate)
    with pytest.raises(BundleRefused, match=match):
        run(pg, b, temp_home)
    nothing_written(pg, inst)
    assert not (temp_home / "filings").exists() or not list((temp_home / "filings").iterdir())


def test_origin_change_across_versions_refused(pg, temp_home):
    def mutate(rs):
        tamper_content(rs, 5, lambda c: c.update(origin="user", edge_assessment="weak", trigger={"kind": "idea", "ref": "e"}))
        next(x for x in rs if x["id"] == 5)["payload"]["origin"] = "user"
    b, inst = bundle_for(1, 5, mutate=mutate)
    with pytest.raises(BundleRefused, match="origin"):
        run(pg, b, temp_home)
    nothing_written(pg, inst)


def test_same_id_other_hash_is_conflict_whole_bundle(pg, temp_home):
    b, inst = bundle_for(1, 2)
    run(pg, b, temp_home)
    b2, _ = bundle_for(1, 2, inst=inst, mutate=lambda rs: rs[1]["payload"].update(note="edited"))
    with pytest.raises(BundleRefused, match="conflict"):
        run(pg, b2, temp_home)
    assert q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0] == 2


def test_same_version_other_hash_refused(pg, temp_home):
    b, inst = bundle_for(1)
    run(pg, b, temp_home)
    r = row(1); r["id"] = 99
    tamper_content([r], 99, lambda c: c.update(claim="a different claim"))
    b2 = seal([r], inst)
    with pytest.raises(BundleRefused, match="conflict|version"):
        run(pg, b2, temp_home)
    assert q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0] == 1


def test_late_receipt_beyond_clock_refused(pg, temp_home):
    """A row 'from the future' (frozen after received_at) is refused: the Registrar's own clock is the bound."""
    b, inst = bundle_for(1)
    with pytest.raises(BundleRefused, match="frozen_at"):
        run(pg, b, temp_home, at=datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc))
    nothing_written(pg, inst)


def test_recreated_database_files_beside_the_old_one(pg, temp_home):
    b1, i1 = bundle_for()
    b2, i2 = bundle_for()
    run(pg, b1, temp_home); r = run(pg, b2, temp_home)
    assert len(r.applied) == 15 and i1 != i2


def test_empty_bundle_is_a_noop(pg, temp_home):
    r = run(pg, seal([], new_instance()), temp_home)
    assert r.applied == [] and r.receipts == [] and r.receipts_file()["receipts"] == []


# ------------------------------------------------------------------------------------- held, unattached, anomalies
def test_verdict_before_its_freeze_is_held_until_a_human_releases_it(pg, temp_home):
    inst = new_instance()
    part = seal([row(3), row(4)], inst)                     # verdict + lifecycle of version 1; the freeze (ids 1, 2) not filed yet
    r = run(pg, part, temp_home)
    assert [h[0] for h in r.held] == [3] and 3 not in [x["filing_id"] for x in r.receipts]
    assert [x["filing_id"] for x in r.receipts] == [4]       # the lifecycle row is applied (unattached: its version is not filed)
    assert q(pg, "SELECT version_filed, lineage_id FROM registrar.lifecycle WHERE instance_id=%s", inst) == [(False, None)]
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", inst)[0][0] == 0
    assert r.receipts_file()["held"][0]["filing_id"] == 3
    # now the whole outbox arrives (nothing was confirmed for the held row, so it is still pending upstream): the verdict STAYS held
    r2 = run(pg, seal([row(i) for i in range(1, 16)], inst), temp_home)
    assert 3 not in [x["filing_id"] for x in r2.receipts] and [h[0] for h in r2.held] == [3]
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", inst)[0][0] == 2
    from registrar import gate
    gate.release(pg["RELEASE"], inst, 3, "tester", "reviewed by hand")      # only a logged human release applies it
    assert q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", inst)[0][0] == 3
    r3 = run(pg, seal([row(i) for i in range(1, 16)], inst), temp_home)
    assert 3 in [x["filing_id"] for x in r3.receipts] and not r3.held
    assert q(pg, "SELECT e.status FROM registrar.filing_events e JOIN registrar.filings f ON f.id=e.filing_id WHERE f.instance_id=%s AND f.outbox_id=3", inst) == [("applied",)]
    assert q(pg, "SELECT status FROM registrar.filings WHERE instance_id=%s AND outbox_id=3", inst) == [("held",)]   # the row itself is never edited


def test_lifecycle_of_never_frozen_draft_is_unattached_without_lineage_or_sim_order(pg, temp_home):
    b, inst = bundle_for(15)
    r = run(pg, b, temp_home)
    assert len(r.applied) == 1 and len(r.receipts) == 1
    assert q(pg, "SELECT lineage_id, version_filed, to_state, actor_role FROM registrar.lifecycle WHERE instance_id=%s", inst) == [(None, False, "withdrawn", "analyst")]
    assert q(pg, "SELECT count(*) FROM registrar.lineages WHERE instance_id=%s", inst)[0][0] == 0


def test_shadow_track_false_is_an_anomaly_but_still_tracked(pg, temp_home):
    b, inst = bundle_for(1, mutate=lambda rs: rs[0]["payload"].update(shadow_track=False))
    run(pg, b, temp_home)
    assert q(pg, "SELECT v.shadow_track_sent, (SELECT count(*) FROM registrar.sim_orders s WHERE s.version_id=v.id) "
                 "FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst) == [(False, 1)]


def test_late_filed_flag_uses_the_rules_lag(pg, temp_home):
    add_rules(pg["APP"], max_ingest_lag_hours=24)
    b, inst = bundle_for(1)
    run(pg, b, temp_home, at=datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc))      # 48 h after the freeze
    b2, inst2 = bundle_for(1)
    run(pg, b2, temp_home, at=datetime(2026, 11, 10, 17, 0, tzinfo=timezone.utc))     # 2 h
    got = lambda i: q(pg, "SELECT v.late_filed, v.lag_seconds FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", i)  # noqa: E731
    assert got(inst) == [(True, 48 * 3600)] and got(inst2) == [(False, 2 * 3600)]


def test_ingest_never_opens_analysts_db(pg, temp_home, monkeypatch):
    """The Registrar reads bundle bytes only: sqlite3 is not even imported by the filing modules."""
    import registrar.bundle as bm, registrar.filing as fm
    for m in (bm, fm):
        assert "sqlite3" not in open(m.__file__).read()
        assert not hasattr(m, "sqlite3")


def test_audit_job_run_is_written_by_cli_ingest(pg, temp_home, monkeypatch, tmp_path, capsys):
    from registrar.cli import main
    b, inst = bundle_for()
    p = tmp_path / "bundle.json"; p.write_bytes(dumps(b))
    out = tmp_path / "receipts.json"
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    with clock.frozen(CLOCK_INGEST):
        assert main(["filing", "ingest", "--from", str(p), "--receipts-out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["source"] == inst and len(data["receipts"]) == 15
    n = q(pg, "SELECT count(*) FROM registrar.job_runs WHERE job='filing_ingest' AND detail->>'instance_id'=%s", inst)[0][0]
    assert n == 1
    # no --source option
    assert main(["filing", "ingest", "--from", str(p), "--source", "x"]) == 2
    # a refused bundle: exit 1, nothing written
    bad = full(); bad["envelope"]["count"] = 1
    p.write_bytes(dumps(bad))
    assert main(["filing", "ingest", "--from", str(p)]) == 1
    assert "count" in capsys.readouterr().out
