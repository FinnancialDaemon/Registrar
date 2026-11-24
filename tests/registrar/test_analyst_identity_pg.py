"""R-99 on real Postgres (migration 0025): the stamp is stored once per version, old bundles read as unknown, replays are idempotent,
the table is append-only, and the identity does not touch content_hash."""
import copy
import uuid

import psycopg
import pytest

from conftest import connect
from registrar import clock
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, dumps, full, reseal_row, row, seal, sha

pytestmark = pytest.mark.postgres

STAMP = {"status": "declared", "vendor": "VendorA", "model": "model-x", "prompt_version": "p1", "prompt_sha256": "c" * 64,
         "prompt_files": ["agents/analyst.md", "skills/thesis/SKILL.md"], "source": "person_declaration"}


@pytest.fixture(autouse=True)
def _rule(pg):
    add_rules(pg["APP"])


def go(pg, rs, home):
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        return ingest(pg["APP"], dumps(seal(rs, inst)), home=home), inst


def ident_rows(pg, inst):
    with connect(pg["RO"]) as c:
        return c.execute("SELECT l.source_thesis_id, v.version, a.status, a.vendor, a.model, a.prompt_version, a.prompt_sha256, a.prompt_files "
                         "FROM registrar.version_analyst a JOIN registrar.thesis_versions v ON v.id=a.version_id "
                         "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s ORDER BY 1,2", (inst,)).fetchall()


def test_old_bundle_without_stamp_is_unknown_and_has_no_stored_row(pg, temp_home):
    r, inst = go(pg, copy.deepcopy(full()["pending"]), temp_home)
    assert len(r.applied) == 15
    rows = ident_rows(pg, inst)
    assert rows and all(x[2] == "unknown" and x[3] is None and x[4] is None for x in rows)
    with connect(pg["RO"]) as c:
        assert c.execute("SELECT count(*) FROM registrar.version_analyst_identity i JOIN registrar.thesis_versions v ON v.id=i.version_id "
                         "JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", (inst,)).fetchone()[0] == 0


def test_stamp_is_stored_hash_unchanged_and_replay_is_idempotent(pg, temp_home):
    r1 = reseal_row(row(1))
    plain_hash = r1["payload"]["content_hash"]
    r1["payload"]["analyst_identity"] = copy.deepcopy(STAMP)
    assert r1["payload"]["content_hash"] == sha(r1["payload"]["content"]) == plain_hash
    rs = [r1]
    res, inst = go(pg, rs, temp_home)
    assert res.applied == [1]
    assert ident_rows(pg, inst) == [(1, 1, "declared", "VendorA", "model-x", "p1", "c" * 64, ["agents/analyst.md", "skills/thesis/SKILL.md"])]
    with clock.frozen(CLOCK_INGEST):
        again = ingest(pg["APP"], dumps(seal(rs, inst)), home=temp_home)
    assert again.duplicate == [1] and not again.applied
    assert len(ident_rows(pg, inst)) == 1


def test_undeclared_is_stored_explicitly_as_undeclared(pg, temp_home):
    r1 = reseal_row(row(1))
    r1["payload"]["analyst_identity"] = {**STAMP, "status": "undeclared", "vendor": None, "model": None, "prompt_version": None,
                                         "prompt_sha256": None, "prompt_files": []}
    _, inst = go(pg, [r1], temp_home)
    assert ident_rows(pg, inst)[0][2:7] == ("undeclared", None, None, None, None)


def test_stamp_cannot_be_edited_or_deleted_even_by_the_owner(pg, temp_home):
    r1 = reseal_row(row(1))
    r1["payload"]["analyst_identity"] = copy.deepcopy(STAMP)
    _, inst = go(pg, [r1], temp_home)
    for dsn in (pg["APP"], pg["OWNER"]):
        for sql in ("UPDATE registrar.version_analyst_identity SET model='x'", "DELETE FROM registrar.version_analyst_identity"):
            with connect(dsn) as c, pytest.raises(psycopg.Error):
                c.execute(sql)


def _a_version_id(pg, temp_home):
    r1 = reseal_row(row(1))
    _, inst = go(pg, [r1], temp_home)
    with connect(pg["RO"]) as c:
        return c.execute("SELECT v.id FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id=v.lineage_id WHERE l.instance_id=%s", (inst,)).fetchone()[0]


@pytest.mark.parametrize("cols,vals", [
    ("status, model, stamp_source", "'undeclared', 'm', 'person_declaration'"),                  # undeclared with a value
    ("status, vendor, stamp_source", "'declared', 'v', 'person_declaration'"),                   # declared without a model
    ("status, stamp_source", "'partial', 'person_declaration'"),                                  # partial with nothing
    ("status, vendor, model, stamp_source", "'declared', 'v', 'm', 'other'"),                     # source pinned
    ("status, vendor, model, prompt_sha256, stamp_source", "'declared', 'v', 'm', repeat('a',64), 'person_declaration'"),   # sha without files
    ("status, vendor, model, stamp_source", "'declared', 'v', E'm\\u200b', 'person_declaration'"),   # zero width char
    ("status, vendor, model, stamp_source", "'declared', 'v', 'cafe' || chr(769), 'person_declaration'"),   # not NFC
])
def test_the_database_enforces_the_stamp_rules(pg, temp_home, cols, vals):
    vid = _a_version_id(pg, temp_home)     # a version really exists, so only a CHECK can refuse
    with connect(pg["OWNER"]) as c:
        # the same-transaction trigger would fire first for an old version: switch it off INSIDE a transaction that is rolled back
        with c.transaction(), pytest.raises(psycopg.errors.CheckViolation):
            c.execute("ALTER TABLE registrar.version_analyst_identity DISABLE TRIGGER identity_same_txn")
            c.execute(f"INSERT INTO registrar.version_analyst_identity (version_id, {cols}) VALUES (%s, {vals})", (vid,))


def test_identity_cannot_be_attributed_to_an_existing_version_later(pg, temp_home):
    """No hindsight: a row may only be inserted in the transaction that created the version."""
    vid = _a_version_id(pg, temp_home)
    with connect(pg["APP"]) as c, pytest.raises(psycopg.Error, match="same transaction"):
        c.execute("INSERT INTO registrar.version_analyst_identity (version_id, status, stamp_source) VALUES (%s, 'undeclared', 'person_declaration')", (vid,))
