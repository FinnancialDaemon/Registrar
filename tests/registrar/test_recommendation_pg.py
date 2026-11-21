"""`recommendation` and `earnings` through a real ingest (Postgres).

The keys are stored in the content copy only (no column), the content
hash is the bundle's, and `registrar thesis list --action` filters on
the representative version's recommendation.action."""
import uuid

import pytest

from conftest import connect
from registrar import clock
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import CLOCK_INGEST, add_rules, dumps, reseal_row, row, seal

pytestmark = pytest.mark.postgres

AVOID = {"action": "avoid", "reason": "Earnings inside the window"}
EARN = {"next_report_date": "2026-11-19", "inside_window": True,
        "source": "datafeeder"}


def _ingest(pg, home):
    add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    r11 = row(11)
    r11["payload"]["content"]["recommendation"] = dict(AVOID)
    r11["payload"]["content"]["earnings"] = dict(EARN)
    reseal_row(r11)
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(1), r11], inst)), home=home)
    return inst, r11["payload"]["content_hash"]


def test_keys_are_kept_in_the_content_copy(pg, temp_home):
    inst, h = _ingest(pg, temp_home)
    with connect(pg["RO"]) as c:
        got = c.execute(
            "SELECT v.content_hash, v.content_json->'recommendation', "
            "v.content_json->'earnings' FROM registrar.thesis_versions v "
            "JOIN registrar.lineages l ON l.id = v.lineage_id "
            "WHERE l.instance_id = %s AND l.source_thesis_id = 2",
            (inst,)).fetchone()
    assert got == (h, AVOID, EARN)


def test_thesis_list_filters_and_shows_the_action(pg, temp_home, capsys,
                                                  monkeypatch):
    inst, _ = _ingest(pg, temp_home)
    monkeypatch.setenv("REGISTRAR_DSN", pg["APP"])
    assert main(["thesis", "list", "--instance", inst]) == 0
    out = capsys.readouterr().out
    assert "action=avoid" in out and "action=none" in out
    assert main(["thesis", "list", "--instance", inst,
                 "--action", "avoid"]) == 0
    out = capsys.readouterr().out
    assert "AAPL" in out and "NVDA" not in out
    assert main(["thesis", "list", "--instance", inst,
                 "--action", "none"]) == 0
    out = capsys.readouterr().out
    assert "NVDA" in out and "AAPL" not in out
    assert main(["thesis", "list", "--action", "buy"]) == 2
