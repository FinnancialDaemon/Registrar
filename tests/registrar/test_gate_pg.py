"""The go-live gate on real Postgres: append-only, recorded before results, `gate check` decides nothing."""
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, gate, track
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, FakePrices, add_rules, backdate_ingest, dumps, full, market, seal

pytestmark = pytest.mark.postgres
ASOF = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
EXAMPLE = json.loads((Path(__file__).resolve().parents[2] / "examples" / "gate_example.json").read_text())


def small(**kw):
    c = json.loads(json.dumps(EXAMPLE))
    c["criteria"] = [{"id": "n", "type": "min_live_forward_lineages", "n": 1},
                     {"id": "dd", "type": "max_drawdown_lt", "pct": 50},
                     {"id": "llm", "type": "llm_beats_rule_v0_forward"},
                     {"id": "att", "type": "attestation", "statement": "role separation"}]
    c.update(kw)
    return c


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


def filed(pg, home):
    """A fresh instance, ingested, with a rules row; returns (instance, rule_version). No outcome yet."""
    rv = add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal(full()["pending"], inst)), home=home)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)     # the server stamps ingest_time; the fixtures are dated in the past
    return inst, rv


def outcomes(pg, inst, rv):
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=ASOF, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=ASOF, instance_id=inst)


def check(pg, inst, rv, now=ASOF):
    with connect(pg["APP"]) as c:
        return gate.check(c, rule_version=rv, instance_id=inst, now=now)


def test_set_stores_hash_and_reason_and_refuses_empty_reason(pg):
    gid = gate.add(pg["APP"], small(), "initial gate, before any result")
    r = q(pg, "SELECT criteria_json, content_hash, reason, created_at FROM registrar.gate WHERE id=%s", gid)[0]
    assert r[0]["criteria"][0]["n"] == 1 and r[1] == gate.content_hash(gate.validate(small())) and r[2].startswith("initial")
    with pytest.raises(gate.GateError, match="reason"):
        gate.add(pg["APP"], small(), "  ")
    with pytest.raises(gate.GateError):
        gate.add(pg["APP"], {"scope": {"origins": ["analyst"]}, "criteria": []}, "x")


def test_gate_is_append_only_by_privilege_and_trigger(pg):
    gate.add(pg["APP"], small(), "r")
    with connect(pg["APP"]) as c:
        for t in ("gate", "gate_attestations"):
            for priv in ("UPDATE", "DELETE", "TRUNCATE"):
                assert not c.execute("SELECT has_table_privilege(current_user, %s, %s)", (f"registrar.{t}", priv)).fetchone()[0]
        for sql in ("UPDATE registrar.gate SET reason='x'", "DELETE FROM registrar.gate", "TRUNCATE registrar.gate CASCADE"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)
    with connect(pg["OWNER"]) as c:
        for sql in ("UPDATE registrar.gate SET reason='x'", "DELETE FROM registrar.gate"):
            with pytest.raises(errors.RaiseException):
                c.execute(sql)
        with pytest.raises(errors.RaiseException):
            c.execute("TRUNCATE registrar.gate CASCADE")


def test_created_at_is_server_time_a_client_cannot_backdate(pg):
    with connect(pg["APP"]) as c:
        row = c.execute("INSERT INTO registrar.gate (created_at, criteria_json, content_hash, reason) VALUES ('2001-01-01', '{}', %s, 'x') RETURNING created_at",
                        ("ab" * 32,)).fetchone()
    assert row[0].year >= 2026


def test_a_change_is_a_new_row_and_the_latest_is_in_force(pg):
    a = gate.add(pg["APP"], small(), "first")
    b = gate.add(pg["APP"], small(scope={"origins": ["user"]}), "tightened scope")
    with connect(pg["APP"]) as c:
        assert gate.latest(c)["id"] == b > a


def test_check_refuses_when_no_gate_row_exists():
    """gate rows can never be deleted, so the empty case is tested on the lookup's own decision: `latest` returns None
    on an empty table and `require_gate(None)` refuses."""
    with pytest.raises(gate.GateRefused, match="no gate"):
        gate.require_gate(None)


def test_check_refuses_when_the_gate_was_recorded_after_the_first_outcome(pg, temp_home):
    inst, rv = filed(pg, temp_home)
    outcomes(pg, inst, rv)
    assert q(pg, "SELECT count(*) FROM registrar.outcomes o JOIN registrar.thesis_versions v ON v.id=o.version_id JOIN registrar.lineages l ON l.id=v.lineage_id "
                 "WHERE l.instance_id=%s", inst)[0][0] > 0
    gate.add(pg["APP"], small(), "recorded after results exist")
    with pytest.raises(gate.GateRefused, match="after the first outcome"):
        check(pg, inst, rv)


def test_check_works_when_the_gate_precedes_every_outcome(pg, temp_home, capsys):
    inst, rv = filed(pg, temp_home)
    gate.add(pg["APP"], small(), "recorded before any result")
    outcomes(pg, inst, rv)
    report = check(pg, inst, rv)
    res = {r.id: r for r in report.results}
    assert res["n"].status == gate.PASS                      # the fixture has live_forward graded lineages
    assert res["dd"].status in (gate.PASS, gate.FAIL)
    assert res["llm"].status == gate.INSUFFICIENT            # no forward rule_v0 data exists: never a pass
    assert res["att"].status == gate.NOT_ATTESTED
    text = gate.format_report(report)
    assert "decides nothing" in text and "INSUFFICIENT DATA" in text


def test_no_outcomes_means_insufficient_data_not_pass(pg, temp_home):
    inst, rv = filed(pg, temp_home)
    gate.add(pg["APP"], small(), "before results")
    res = {r.id: r.status for r in check(pg, inst, rv).results}
    assert res["n"] == gate.INSUFFICIENT and res["dd"] == gate.INSUFFICIENT


def test_attestation_is_recorded_by_the_user_and_can_be_retracted(pg, temp_home):
    inst, rv = filed(pg, temp_home)
    gid = gate.add(pg["APP"], small(), "before results")
    with pytest.raises(gate.GateError, match="not an attestation"):
        gate.attest(pg["APP"], "n", True, "I say so")
    with pytest.raises(gate.GateError, match="note"):
        gate.attest(pg["APP"], "att", True, " ")
    gate.attest(pg["APP"], "att", True, "tested on both hosts 2027-01-05")
    assert {r.id: r.status for r in check(pg, inst, rv).results}["att"] == gate.ATTESTED
    gate.attest(pg["APP"], "att", False, "a defect reopened")
    assert {r.id: r.status for r in check(pg, inst, rv).results}["att"] == gate.NOT_ATTESTED
    assert q(pg, "SELECT count(*) FROM registrar.gate_attestations WHERE gate_id=%s", gid)[0][0] == 2


def test_a_new_gate_row_starts_with_no_attestations(pg, temp_home):
    inst, rv = filed(pg, temp_home)
    gate.add(pg["APP"], small(), "g1")
    gate.attest(pg["APP"], "att", True, "yes")
    gate.add(pg["APP"], small(), "g2 before results")
    assert {r.id: r.status for r in check(pg, inst, rv).results}["att"] == gate.NOT_ATTESTED


def test_tampered_hash_is_refused_at_check(pg, temp_home):
    inst, rv = filed(pg, temp_home)
    with connect(pg["APP"]) as c:
        c.execute("INSERT INTO registrar.gate (criteria_json, content_hash, reason) VALUES (%s, %s, 'bad hash')",
                  (json.dumps(gate.validate(small())), "ab" * 32))
        with pytest.raises(gate.GateRefused, match="content_hash"):
            gate.check(c, rule_version=rv, instance_id=inst, now=ASOF)


def test_cli_set_show_check_attest(pg, temp_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    inst, rv = filed(pg, temp_home)
    f = tmp_path / "gate.json"
    f.write_text(json.dumps(small()))
    assert main(["gate", "set", "--from", str(f)]) == 2                                           # --reason is required
    assert main(["gate", "set", "--from", str(f), "--reason", "before results"]) == 0
    assert "gate" in capsys.readouterr().out
    assert main(["gate", "show"]) == 0 and "before results" in capsys.readouterr().out
    assert main(["gate", "attest", "att", "--note", "checked"]) == 0
    outcomes(pg, inst, rv)
    assert main(["gate", "check", "--rule-version", str(rv), "--instance", inst]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "ATTESTED" in out and "decides nothing" in out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"scope": {"origins": ["analyst"]}, "criteria": []}))
    assert main(["gate", "set", "--from", str(bad), "--reason", "x"]) == 1
    # a gate set after results: set warns, check refuses with exit 1
    assert main(["gate", "set", "--from", str(f), "--reason", "late"]) == 0
    assert "WARN" in capsys.readouterr().out
    assert main(["gate", "check", "--rule-version", str(rv), "--instance", inst]) == 1
    assert "after the first outcome" in capsys.readouterr().out


def test_gate_module_does_not_import_predictor():
    import ast
    src = Path(gate.__file__).read_text()
    assert not [n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.Import, ast.ImportFrom)) and "predictor" in ast.dump(n)]
