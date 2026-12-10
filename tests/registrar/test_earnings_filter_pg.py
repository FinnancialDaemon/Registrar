"""`earnings_filter` on real Postgres: migration 0026 over existing rows, legacy two-key rules rows, the refusal of a filter pick
under such a row (whole bundle, retryable, nothing lost), separate grading, and the Analyst-only gate."""
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from conftest import connect
from registrar import clock, gate, migrate as M, track, track_record as T
from registrar.bundle import BundleRefused
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, GOOD_RULES, FakePrices, add_rules, backdate_ingest, dumps, market, relabel, row, seal

pytestmark = pytest.mark.postgres
ASOF = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
LEGACY = {**GOOD_RULES, "min_sample": 1, "provenance_required": {"analyst": [], "user": []}}


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


def legacy_rules(pg) -> int:
    """A row as recorded before the third origin: `rules add` refuses that shape now, so it is inserted directly."""
    with connect(pg["APP"]) as c:
        return c.execute("INSERT INTO registrar.rules (params, note) VALUES (%s, 'legacy two-key row (test)') RETURNING version",
                         (Jsonb(LEGACY),)).fetchone()[0]


def analyst_rows():
    return [row(i) for i in range(1, 11)]


def pick_rows():
    """Thesis 1 of the fixture again, as thesis 4 with later outbox ids and origin earnings_filter."""
    out = analyst_rows()
    for r in out:
        r["id"] += 100
        r["thesis_id"] = 4
        if r["kind"] == "frozen_thesis":
            r["payload"]["thesis_id"] = 4
    return relabel(out, "earnings_filter")


def go(pg, home, rows, inst):
    with clock.frozen(CLOCK_INGEST):
        return ingest(pg["APP"], dumps(seal(rows, inst)), home=home)


def new_instance():
    return "an-" + uuid.uuid4().hex


def counts(pg, inst):
    return (q(pg, "SELECT count(*) FROM registrar.filings WHERE instance_id=%s", inst)[0][0],
            q(pg, "SELECT count(*) FROM registrar.lineages WHERE instance_id=%s", inst)[0][0])


def origins(pg, inst):
    return q(pg, "SELECT source_thesis_id, origin FROM registrar.lineages WHERE instance_id=%s ORDER BY 1", inst)


# ------------------------------------------------------------------------------------------------ legacy two-key rows
def test_under_a_legacy_row_analyst_and_user_file_as_before(pg, temp_home):
    rv = legacy_rules(pg)
    inst = new_instance()
    r = go(pg, temp_home, analyst_rows() + [row(11)], inst)
    assert len(r.applied) == 11 and origins(pg, inst) == [(1, "analyst"), (2, "user")]
    assert {x[0] for x in q(pg, "SELECT p.rule_version FROM registrar.version_provenance p JOIN registrar.thesis_versions v ON v.id=p.version_id "
                                "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)} == {rv}


def test_track_label_and_track_record_work_on_a_legacy_row(pg, temp_home, monkeypatch, capsys):
    rv = legacy_rules(pg)
    inst = new_instance()
    go(pg, temp_home, analyst_rows(), inst)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)
    t = track.run_track(pg["APP"], FakePrices(market()), now=ASOF, instance_id=inst)          # latest row = the legacy one
    assert t["errors"] == 0 and t["written"] == 2
    assert track.run_label(pg["APP"], now=ASOF, instance_id=inst)["written"] == 2
    rec = T.track_record(pg["RO"], instance_id=inst, replay_mode="live_forward")
    assert rec["min_sample"] == 1 and [(c["rule_version"], c["origin"], c["n_lineages"]) for c in rec["cohorts"]] == [(rv, "analyst", 1)]
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    assert main(["rules", "show"]) == 0 and "legacy two-key row" in capsys.readouterr().out


def test_cli_rules_add_refuses_two_keys_and_stores_nothing(pg, temp_home, tmp_path, monkeypatch, capsys):
    import json
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    before = q(pg, "SELECT count(*) FROM registrar.rules")
    f = tmp_path / "rules.json"; f.write_text(json.dumps(LEGACY))
    assert main(["rules", "add", "--from", str(f)]) == 1
    assert "earnings_filter" in capsys.readouterr().out and q(pg, "SELECT count(*) FROM registrar.rules") == before


def test_a_filter_pick_under_a_legacy_row_refuses_the_whole_bundle_and_can_be_retried(pg, temp_home, tmp_path, monkeypatch, capsys):
    legacy_rules(pg)
    inst = new_instance()
    bundle = tmp_path / "bundle.json"; bundle.write_bytes(dumps(seal(analyst_rows() + pick_rows(), inst)))
    receipts = tmp_path / "receipts.json"
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    args = ["filing", "ingest", "--from", str(bundle), "--receipts-out", str(receipts)]
    data = bundle.read_bytes()
    with clock.frozen(CLOCK_INGEST):
        assert main(args) == 1
    out = capsys.readouterr().out
    assert "REFUSED" in out and "row 101" in out and "registrar rules add --from" in out
    # nothing stored, nothing archived, no receipt (so Analysts keeps every row pending), the bundle untouched, the failure logged
    assert counts(pg, inst) == (0, 0) and not receipts.exists() and bundle.read_bytes() == data
    assert not list(temp_home.glob("filings/*.json"))
    assert q(pg, "SELECT status FROM registrar.job_runs WHERE detail->>'instance_id'=%s", inst) == [("fail",)]
    add_rules(pg["APP"])
    with clock.frozen(CLOCK_INGEST):
        assert main(args) == 0
    assert counts(pg, inst) == (20, 2) and origins(pg, inst) == [(1, "analyst"), (4, "earnings_filter")]
    assert len(__import__("json").loads(receipts.read_text())["receipts"]) == 20


def test_verdicts_and_lifecycle_of_a_pick_need_no_provenance_key(pg, temp_home):
    legacy_rules(pg)
    rs = [r for r in pick_rows() if r["kind"] != "frozen_thesis"]
    r = go(pg, temp_home, rs, new_instance())
    assert r.held and r.applied                            # as for the other origins: verdicts held, lifecycle applied unattached


# ------------------------------------------------------------------------------------------------ filing and grading
@pytest.mark.parametrize("first,second", [("user", "earnings_filter"), ("earnings_filter", "analyst")])
def test_a_lineage_never_changes_origin(pg, temp_home, first, second):
    add_rules(pg["APP"])
    inst = new_instance()
    go(pg, temp_home, relabel([row(1)], first), inst)
    with pytest.raises(BundleRefused, match="origin changed"):
        go(pg, temp_home, relabel([row(5)], second), inst)
    assert origins(pg, inst) == [(1, first)]


def test_the_database_allows_exactly_the_three_origins(pg, temp_home):
    add_rules(pg["APP"])
    inst = new_instance()
    go(pg, temp_home, [row(1)], inst)
    fid = q(pg, "SELECT first_filing_id FROM registrar.lineages WHERE instance_id=%s", inst)[0][0]
    sql = "INSERT INTO registrar.lineages (instance_id, source_thesis_id, subject, origin, first_filing_id) VALUES (%s,%s,'AAA',%s,%s)"
    with connect(pg["APP"]) as c:
        c.execute(sql, (inst, 900, "earnings_filter", fid))
        with pytest.raises(errors.CheckViolation):
            c.execute(sql, (inst, 901, "robot", fid))


def test_picks_are_graded_apart_and_an_analyst_gate_ignores_them(pg, temp_home, monkeypatch, capsys):
    rv = add_rules(pg["APP"], min_sample=1)
    only = {"scope": {"origins": ["analyst"]}, "criteria": [{"id": "n", "type": "min_live_forward_lineages", "n": 1}]}
    gate.add(pg["APP"], only, "recorded before any outcome")
    inst = new_instance()
    go(pg, temp_home, analyst_rows() + pick_rows(), inst)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=ASOF, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=ASOF, instance_id=inst)
    rec = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, replay_mode="live_forward")
    assert [(c["origin"], c["n_lineages"]) for c in rec["cohorts"]] == [("analyst", 1), ("earnings_filter", 1)]
    for o in ("analyst", "earnings_filter"):
        one = T.track_record(pg["RO"], origin=o, instance_id=inst, rule_version=rv)
        assert [(c["origin"], c["n_lineages"]) for c in one["cohorts"]] == [(o, 1)] and one["pending_counsel_lineages"] == 0
    assert T.track_record(pg["RO"], origin="user", instance_id=inst, rule_version=rv)["cohorts"] == []
    with connect(pg["APP"]) as c:
        rep = gate.check(c, rule_version=rv, instance_id=inst, now=ASOF)
        assert rep.results[0].detail.startswith("1 graded")
        assert sum(next(iter(rep.provenance.values()))) == 1          # the provenance line covers in-scope lineages only
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    assert main(["thesis", "list", "--instance", inst, "--origin", "earnings_filter"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1 and f"{inst}:4" in lines[0] and " earnings_filter " in lines[0]


# ------------------------------------------------------------------------------------------------ migration 0026 over existing rows
def rebuild(pg, monkeypatch=None, upto=None):
    with connect(pg["OWNER"]) as c:
        c.execute("DROP SCHEMA IF EXISTS registrar CASCADE")
        c.execute("DROP SCHEMA IF EXISTS predictor CASCADE")
    if upto is None:
        return M.migrate(pg["OWNER"])
    every = M.available()
    with monkeypatch.context() as m:
        m.setattr(M, "available", lambda plane="registrar": [x for x in every if x[0] <= upto])
        return M.migrate(pg["OWNER"])


def snapshot(pg):
    return {t: q(pg, f"SELECT * FROM registrar.{t} ORDER BY 1") for t in
            ("rules", "gate", "filings", "lineages", "thesis_versions", "version_provenance", "tracking", "outcomes", "lineage_rep")}


def test_migration_0026_on_a_database_with_existing_rows(pg, temp_home, monkeypatch):
    try:
        assert rebuild(pg, monkeypatch, upto=25)[-1] == 25
        legacy_rules(pg)
        gate.add(pg["APP"], {"scope": {"origins": ["analyst"]}, "criteria": [{"id": "a", "type": "attestation", "statement": "s"}]}, "before 0026")
        inst = new_instance()
        go(pg, temp_home, analyst_rows() + [row(11), row(13)], inst)
        backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)
        track.run_track(pg["APP"], FakePrices(market()), now=ASOF)
        track.run_label(pg["APP"], now=ASOF)
        before = snapshot(pg)
        assert len(before["lineages"]) == 2 and before["outcomes"]
        add_rules(pg["APP"])
        with pytest.raises(errors.CheckViolation):           # the old constraint: the refusal is a rollback, nothing stored
            go(pg, temp_home, pick_rows(), inst)
        assert counts(pg, inst) == (len(before["filings"]), 2)
        before = snapshot(pg)
        assert M.migrate(pg["OWNER"]) == [26, 27]            # 0027 (the plane record) is newer; a legacy database becomes plane registrar
        assert snapshot(pg) == before                        # no existing row touched
        assert M.migrate(pg["OWNER"]) == []
        assert len(go(pg, temp_home, pick_rows(), inst).applied) == 10
        assert origins(pg, inst) == [(1, "analyst"), (2, "user"), (4, "earnings_filter")]
        got = q(pg, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='registrar.lineages'::regclass AND conname='lineages_origin_check'")
        assert len(got) == 1 and "earnings_filter" in got[0][0]
        with connect(pg["APP"]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute("UPDATE registrar.lineages SET origin='user'")
    finally:
        rebuild(pg)                                          # leave the session database fully migrated for the other tests
