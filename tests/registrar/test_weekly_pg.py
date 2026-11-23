"""`registrar report weekly` against Postgres: read-only (registrar_ro
only), graded theses, counts and real fills beside the simulated
result."""
import uuid
from datetime import datetime, timezone

import pytest

from registrar import clock, track
from registrar import orders as O
from registrar import weekly as W
from registrar.cli import main
from registrar.filing import ingest
from s4_helpers import (CLOCK_INGEST, FakePrices, add_rules, dumps, market,
                        row, seal)

pytestmark = pytest.mark.postgres
ASOF = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)


@pytest.fixture
def graded(pg, temp_home):
    rv = add_rules(pg["APP"])
    inst = "an-" + uuid.uuid4().hex
    with clock.frozen(CLOCK_INGEST):
        ingest(pg["APP"], dumps(seal([row(i) for i in range(1, 16)], inst)),
               home=temp_home)
    track.run_track(pg["APP"], FakePrices(market()), rule_version=rv,
                    now=ASOF, instance_id=inst)
    track.run_label(pg["APP"], rule_version=rv, now=ASOF, instance_id=inst)
    with clock.frozen(ASOF):
        O.report(pg["APP"], thesis=f"{inst}:1", kind="entry", side="buy",
                 qty="10", price="192", at="2026-11-12T14:35:00Z")
        O.report(pg["APP"], thesis=f"{inst}:1", kind="exit", side="sell",
                 qty="10", price="205", at="2026-11-17T15:00:00Z")
    return rv


def test_weekly_report_sections(pg, graded):
    text = W.weekly(pg["RO"], days=7, rule_version=graded)
    for head in ("INFORME SEMANAL", "== Operaciones simuladas abiertas ==",
                 "== Tesis calificadas en los ultimos 7 dias ==",
                 "== Conteos", "== Real frente a simulado =="):
        assert head in text
    assert "NVDA v2 analyst: hit" in text          # labelled just now
    assert "por origen:" in text and "analyst" in text and "user" in text
    assert "por veredicto de Counsel:" in text and "approve" in text
    # the test DB is shared with other tests, so other actions may be counted too: only require "none" among them
    line = next(l for l in text.splitlines() if "por recomendacion (action):" in l)
    assert "none " in line
    assert "real entrada 10 @ 192, salida 10 @ 205" in text
    assert "R-multiple: n/a" in text


def test_weekly_refuses_a_writing_role(pg, graded):
    with pytest.raises(W.WeeklyError, match="registrar_ro only"):
        W.weekly(pg["APP"], days=7)


def test_cli(pg, graded, capsys, monkeypatch):
    monkeypatch.setenv("REGISTRAR_RO_DSN", pg["RO"])
    assert main(["report", "weekly", "--days", "3"]) == 0
    assert "ultimos 3 dias" in capsys.readouterr().out
