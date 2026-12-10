"""User decisions 2026-11-18: (2) a held verdict is released only by a logged human action, (3) received_at is an unverified client
claim that never decides a cut or a grade, (4) provenance the bundle cannot carry is shown as absent and can be filtered on."""
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from psycopg import errors

import registrar
from conftest import connect
from registrar import clock, filing, gate, provenance, track, track_record as T
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, FakePrices, add_rules, backdate_ingest, dumps, full, market, reseal_row, row, seal

pytestmark = pytest.mark.postgres
ASOF = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)
GATE = {"scope": {"origins": ["analyst", "user"]}, "criteria": [{"id": "a", "type": "attestation", "statement": "s"}]}


def q(pg, sql, *args):
    with connect(pg["RO"]) as c:
        return c.execute(sql, args).fetchall()


def run(pg, home, rows, inst, at=CLOCK_INGEST):
    with clock.frozen(at):
        return ingest(pg["APP"], dumps(seal(rows, inst)), home=home)


def verdicts(pg, inst):
    return q(pg, "SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.filings f ON f.id=c.filing_id WHERE f.instance_id=%s", inst)[0][0]


# ------------------------------------------------------------------------------------------------ (2) held verdict
@pytest.fixture
def held(pg, temp_home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    r = run(pg, temp_home, [row(3)], inst)                  # the verdict arrives before its freeze: held
    assert [h[0] for h in r.held] == [3]
    return inst


def test_held_verdict_stays_held_when_its_freeze_arrives(pg, temp_home, held):
    r2 = run(pg, temp_home, [row(i) for i in range(1, 16)], held)
    assert 3 not in [x["filing_id"] for x in r2.receipts] and [h[0] for h in r2.held] == [3]
    assert "released" in r2.held[0][1] or "human" in r2.held[0][1]
    assert verdicts(pg, held) == 2                          # the other two verdicts; nothing applied for outbox id 3
    r3 = run(pg, temp_home, [row(i) for i in range(1, 16)], held)   # and again: still held, never expiring
    assert [h[0] for h in r3.held] == [3] and verdicts(pg, held) == 2
    assert q(pg, "SELECT count(*) FROM registrar.filing_releases r JOIN registrar.filings f ON f.id=r.filing_id WHERE f.instance_id=%s", held)[0][0] == 0


def test_release_needs_who_and_a_reason(pg, temp_home, held):
    run(pg, temp_home, [row(i) for i in range(1, 16)], held)
    for by, why in (("", "ok"), ("  ", "ok"), ("ana", ""), ("ana", "   ")):
        with pytest.raises(gate.GateError):
            gate.release(pg["RELEASE"], held, 3, by, why)
    assert verdicts(pg, held) == 2


def test_release_before_the_version_is_filed_is_refused(pg, temp_home, held):
    with pytest.raises(gate.GateError, match="not filed"):
        gate.release(pg["RELEASE"], held, 3, "ana", "reviewed")


def test_release_logs_who_when_why_applies_once_and_the_receipt_follows(pg, temp_home, held):
    run(pg, temp_home, [row(i) for i in range(1, 16)], held)
    rid = gate.release(pg["RELEASE"], held, 3, "Ana H", "Counsel's concern reviewed by hand")
    assert verdicts(pg, held) == 3
    got = q(pg, "SELECT released_by, reason, ingest_time FROM registrar.filing_releases WHERE id=%s", rid)[0]
    assert got[0] == "Ana H" and got[1].startswith("Counsel") and got[2].year >= 2026
    with pytest.raises(gate.GateError):
        gate.release(pg["RELEASE"], held, 3, "Ana H", "again")  # releasing twice is refused
    r = run(pg, temp_home, [row(i) for i in range(1, 16)], held)   # the Analysts side re-presents the row: now a duplicate with a receipt
    assert 3 in [x["filing_id"] for x in r.receipts] and not r.held
    assert q(pg, "SELECT status FROM registrar.filings WHERE instance_id=%s AND outbox_id=3", held) == [("held",)]   # never edited


def test_release_is_append_only_and_only_for_held_verdicts(pg, temp_home, held):
    run(pg, temp_home, [row(i) for i in range(1, 16)], held)
    gate.release(pg["RELEASE"], held, 3, "ana", "why")
    with connect(pg["RELEASE"]) as c:
        for sql in ("UPDATE registrar.filing_releases SET reason='x'", "DELETE FROM registrar.filing_releases", "TRUNCATE registrar.filing_releases"):
            with pytest.raises(errors.InsufficientPrivilege):
                c.execute(sql)
        fid = c.execute("SELECT id FROM registrar.filings WHERE instance_id=%s AND outbox_id=1", (held,)).fetchone()[0]
        with pytest.raises(errors.RaiseException, match="nothing to release"):
            c.execute("INSERT INTO registrar.filing_releases (filing_id, released_by, reason) VALUES (%s,'a','b')", (fid,))
    with connect(pg["OWNER"]) as c:
        for sql in ("UPDATE registrar.filing_releases SET reason='x'", "DELETE FROM registrar.filing_releases"):
            with pytest.raises(errors.RaiseException):
                c.execute(sql)


def test_cli_release_needs_a_human_terminal_and_gate_check_shows_the_state(pg, temp_home, held, monkeypatch, capsys):
    from registrar import cli
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["RO"])
    monkeypatch.setenv("REGISTRAR_RELEASE_DSN", pg["RELEASE"])
    run(pg, temp_home, [row(i) for i in range(1, 16)], held)
    args = ["gate", "release", "--instance", held, "--filing", "3", "--by", "Ana H", "--reason", "reviewed"]
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: False)
    assert main(args) == 1 and "terminal" in capsys.readouterr().out
    assert verdicts(pg, held) == 2
    gate.add(pg["APP"], {"scope": {"origins": ["analyst", "user"]}, "criteria": [{"id": "a", "type": "attestation", "statement": "s"}]}, "r")
    rv = add_rules(pg["APP"])
    assert main(["gate", "check", "--instance", held, "--rule-version", str(rv)]) in (0, 1)
    out = capsys.readouterr().out
    assert "held verdict" in out and "1 held" in out and "not released" in out
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(cli, "_tty_confirm", lambda prompt: "3")
    assert main(args) == 0 and verdicts(pg, held) == 3
    assert main(["gate", "check", "--instance", held, "--rule-version", str(rv)]) in (0, 1)
    out = capsys.readouterr().out
    assert "released by Ana H" in out and "reviewed" in out


# ------------------------------------------------------------------------------------------------ (3) client claim
def seeded_instance(pg, home, claim_clock):
    rv = add_rules(pg["APP"], min_sample=1)
    gate.add(pg["APP"], GATE, "recorded before any outcome")
    inst = "an-" + uuid.uuid4().hex
    run(pg, home, full()["pending"], inst, at=claim_clock)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)          # the SERVER stamp, identical in every run
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=ASOF, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=ASOF, instance_id=inst)
    return inst, rv


def snapshot(pg, inst, rv):
    with connect(pg["APP"]) as c:
        rows, _ = gate.load_rows(c, rv, ["analyst", "user"], inst)
    rec = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, replay_mode="live_forward")
    return ([(r["lineage_id"] - rows[0]["lineage_id"], r["label"], r["live_forward"], str(r["trade_ret_pct"])) for r in rows],
            [(c["origin"], c["n_lineages"], c["hit"], c["miss"], c.get("hit_rate")) for c in rec["cohorts"]], rec["not_live_forward_excluded"])


def test_a_wrong_client_received_at_cannot_change_a_cut_or_a_grade(pg, temp_home):
    claims = [datetime(2026, 11, 10, 17, 0, tzinfo=timezone.utc),      # right after the freezes
              datetime(2026, 11, 11, 7, 59, tzinfo=timezone.utc),
              datetime(2031, 1, 1, tzinfo=timezone.utc)]                # far in the future
    snaps = []
    for c in claims:
        inst, rv = seeded_instance(pg, temp_home, c)
        stored = q(pg, "SELECT DISTINCT v.client_received_at FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", inst)
        assert stored == [(c,)]                                          # stored as claimed, labelled
        snaps.append(snapshot(pg, inst, rv))
    assert snaps[0][0] and any(s[2] for s in snaps[0][0])                 # the cut is not vacuous
    assert snaps[0] == snaps[1] == snaps[2]


def test_the_cut_follows_the_server_ingest_time_not_the_claim(pg, temp_home):
    """Control: with the SAME client claim, moving only the server stamp past the decision cutoff flips live_forward."""
    inst, rv = seeded_instance(pg, temp_home, CLOCK_INGEST)
    with connect(pg["APP"]) as c:
        assert any(r["live_forward"] for r in gate.load_rows(c, rv, ["analyst", "user"], inst)[0])
    backdate_ingest(pg["OWNER"], inst, datetime(2026, 12, 1, tzinfo=timezone.utc))
    with connect(pg["APP"]) as c:
        assert not any(r["live_forward"] for r in gate.load_rows(c, rv, ["analyst", "user"], inst)[0])
    assert snapshot(pg, inst, rv)[2] > 0


def test_nothing_in_the_registrar_code_reads_the_client_claim():
    src = Path(registrar.__file__).parent
    for f in src.glob("*.py"):
        lines = [l for l in f.read_text().splitlines() if "received_at" in l]
        if f.name == "filing.py":
            assert lines and all("client_received_at" in l for l in lines)       # written for audit, labelled
        elif f.name in ("hub_ingest.py", "hub_track.py", "hub_calendar.py", "hub_repo.py", "hub_api.py"):
            pass   # plane=hub: `received_at` is stamped by the Hub's own ingest (clock.now()), never read from a bundle (hub_repo and hub_api only report that stamp); hub_bundle.py is held to the rule
        else:
            assert not lines, f"{f.name} must not read the client claim: {lines}"


# ------------------------------------------------------------------------------------------------ (4) provenance absent
def lens_instance(pg, home):
    rv = add_rules(pg["APP"], min_sample=1)
    gate.add(pg["APP"], GATE, "recorded before any outcome")
    inst = "an-" + uuid.uuid4().hex
    t1 = reseal_row(row(1)); t1["payload"]["content"]["lens"] = {"name": "growth", "version": "3"}; reseal_row(t1)
    v1 = row(3); v1["payload"]["content_hash"] = t1["payload"]["content_hash"]
    run(pg, home, [t1, v1, row(11), row(13)], inst)
    backdate_ingest(pg["OWNER"], inst, CLOCK_INGEST)
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv, now=ASOF, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=ASOF, instance_id=inst)
    return inst, rv


def test_track_record_shows_every_provenance_field_present_or_absent(pg, temp_home):
    inst, rv = lens_instance(pg, temp_home)
    rec = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, replay_mode="live_forward")
    assert rec["cohorts"]
    for c in rec["cohorts"]:
        p = c["provenance"]
        assert set(p["fields"]) == set(provenance.FIELDS) and "never guessed" in p["note"]
        for f in provenance.FIELDS:
            assert p["fields"][f]["present"] + p["fields"][f]["absent"] == c["n_lineages"]
        for f in ("analyst_model", "analyst_vendor", "prompt_version", "predictor_code_hash"):
            assert p["fields"][f] == {"present": 0, "absent": c["n_lineages"], "carried_by_format": False}
    analyst = [c for c in rec["cohorts"] if c["origin"] == "analyst"][0]
    assert analyst["provenance"]["fields"]["lens_name"]["present"] == analyst["n_lineages"] > 0
    user = [c for c in rec["cohorts"] if c["origin"] == "user"][0]
    assert user["provenance"]["fields"]["lens_name"]["absent"] == user["n_lineages"] > 0


def test_track_record_can_be_restricted_to_theses_that_have_the_provenance(pg, temp_home):
    inst, rv = lens_instance(pg, temp_home)
    rec = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, replay_mode="live_forward", provenance_present=["lens_name"])
    assert rec["filters"]["provenance_present"] == ["lens_name"]
    assert {c["origin"] for c in rec["cohorts"]} == {"analyst"}
    none = T.track_record(pg["RO"], instance_id=inst, rule_version=rv, provenance_present=["analyst_model"])
    assert none["cohorts"] == [] and none["filters"]["provenance_present"] == ["analyst_model"]   # not carried: nothing qualifies, nothing guessed
    with pytest.raises(T.TrackRecordError):
        T.track_record(pg["RO"], provenance_present=["nope"])


def test_gate_check_and_thesis_list_show_absence(pg, temp_home, capsys, monkeypatch):
    inst, rv = lens_instance(pg, temp_home)
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    with connect(pg["APP"]) as c:
        rep = gate.check(c, rule_version=rv, instance_id=inst, now=ASOF)
    text = gate.format_report(rep)
    assert "provenance" in text and "analyst_model absent" in text
    assert main(["thesis", "list", "--instance", inst]) == 0
    out = capsys.readouterr().out
    assert "provenance=lens_name,lens_version" in out and "provenance=absent" in out
