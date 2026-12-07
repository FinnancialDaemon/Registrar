"""Hub gate on a real Postgres (plane=hub database): snapshots, published-only, the owner's numbers, the reader's views."""
import json

import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, hub_gate, hub_settings
from registrar.cli import main

import hub_helpers as H
from test_hub_pg import configure, events, filed, hub, q, run_ingest, track   # noqa: F401  (fixtures and helpers of the Hub tests)

pytestmark = pytest.mark.postgres

GATE = {"gate_min_closed_filled": "1", "gate_min_span_days": "1", "gate_min_mean_excess_pct": "0", "confidence_level": "0.90",
        "bootstrap_seed": "7", "bootstrap_resamples": "200"}


def set_all(d, **over):
    for k, v in {**GATE, **over}.items():
        hub_settings.set_value(d["OWNER"], k, v)


def test_snapshot_with_nothing_set_is_closed_unset_and_names_every_missing_number(hub):
    d, desk = hub
    filed(d, desk)
    track(d, H.FakePrices(H.market()))
    r = hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    assert r["state"] == "closed: unset" and set(r["missing"]) == set(hub_settings.GATE_KEYS) and r["n"] == 1
    assert q(d["OWNER"], "SELECT horizon, state FROM registrar.gate_snapshot") == [("SWING", "closed: unset")]


def test_only_closed_filled_outcomes_of_published_theses_count(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(idea_id="pub"), name="a")
    H.write(desk, H.make(idea_id="rej", verdict="reject"), name="b")        # filed and tracked, never published
    assert [x.result for x in run_ingest(d, desk)] == ["ingested", "ingested"]
    track(d, H.FakePrices(H.market()))
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.outcome") == [(2,)]
    set_all(d)
    r = hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    assert r["n"] == 1 and r["clusters"] == 1 and r["mean_excess_pct"] == "5.000000"
    assert r["state"] == "open"            # n=1 >= 1, span 1 day, mean 5 >= 0, every resample is 5 so the lower bound is 5 > 0
    set_all(d, gate_min_closed_filled="2")
    assert hub_gate.snapshot(d["TRACKER"], now=H.NOW)["state"] == "closed: criteria"


def test_snapshots_are_append_only_and_the_legacy_gate_table_stays_readable(hub):
    d, desk = hub
    hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.gate_snapshot") == [(2,)]
    with connect(d["OWNER"]) as c, pytest.raises(errors.Error):
        c.execute("UPDATE registrar.gate_snapshot SET state = 'open'")
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.gate") == [(0,)]         # v1.4 table: still there, still readable


def test_the_reader_sees_snapshots_and_settings_only_through_views(hub):
    d, desk = hub
    set_all(d)
    hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    assert q(d["RO"], "SELECT state FROM registrar.public_gate_snapshot") == [("closed: criteria",)]
    assert dict(q(d["RO"], "SELECT key, value FROM registrar.reader_settings"))["confidence_level"] == "0.90"
    for t in ("gate_snapshot", "hub_settings"):
        with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(f"SELECT * FROM registrar.{t}")


def test_cli_gate_snapshot_and_track_append_a_snapshot(hub, monkeypatch, capsys):
    d, desk = hub
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", d["TRACKER"])
    prices = H.FakePrices(H.market())
    with clock.frozen(H.NOW):
        assert main(["--plane", "hub", "gate-snapshot"]) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "closed: unset"
        configure(d)
        assert main(["--plane", "hub", "track"], source=prices) == 0
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.gate_snapshot") == [(2,)]
    assert main(["--plane", "registrar", "gate-snapshot"]) == 1
