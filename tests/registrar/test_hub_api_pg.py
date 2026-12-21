"""The Hub read API over a real Postgres through the registrar_ro views: visibility, paging, stats, gate, end to end over HTTP."""
import json
from datetime import datetime
import threading
import urllib.error
import urllib.request

import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, hub_api, hub_auth, hub_gate, hub_repo, hub_settings
from registrar.cli import main

import hub_helpers as H
from test_hub_pg import configure, filed, hub, q, run_ingest, track   # noqa: F401

pytestmark = pytest.mark.postgres


@pytest.fixture()
def api(hub, tmp_path):
    d, desk = hub
    auth = tmp_path / "api-auth.db"
    store = hub_auth.AuthStore(auth, clock)
    _, token = store.create("reader", ttl="30d")
    app = hub_api.HubApp(hub_api.Ctx(repo=hub_repo.PgRepo(d["RO"]), auth_db=auth, clock=clock))
    h = {"Authorization": f"Bearer {token}"}

    def get(path):
        r = app.handle("GET", path, h)
        return r.status, r.body
    return d, desk, get


def two_ideas(d, desk):
    configure(d)
    H.write(desk, H.make(idea_id="pub"), name="a")
    H.write(desk, H.make(idea_id="secret", origin="user", visibility="submitter", verdict="reject", symbol="HIDE"), name="b")
    assert sorted(x.result for x in run_ingest(d, desk)) == ["ingested", "ingested"]


def test_no_route_returns_a_submitter_row_or_its_ticker(api):
    d, desk, get = api
    two_ideas(d, desk)
    track(d, H.FakePrices({**H.market(), "HIDE": H.flat("50")}))
    for path in ("/v1/theses", "/v1/theses/th-pub", "/v1/theses/th-pub/events", "/v1/theses/th-pub/outcome", "/v1/gate"):
        s, b = get(path)
        assert s == 200 and "HIDE" not in json.dumps(b) and "secret" not in json.dumps(b), path
    s, b = get("/v1/theses/th-secret")
    assert s == 404
    assert get("/v1/theses/th-secret/events")[0] == 404 and get("/v1/theses/th-secret/outcome")[0] == 404
    assert [t["thesis_id"] for t in get("/v1/theses")[1]["theses"]] == ["th-pub"]


def test_the_reader_role_cannot_see_submitter_rows_even_by_a_direct_query(api):
    d, desk, get = api
    two_ideas(d, desk)
    assert q(d["RO"], "SELECT idea_id FROM registrar.public_idea") == [("pub",)]
    assert q(d["RO"], "SELECT count(*) FROM registrar.stats_idea_grade") == [(0,)]
    for sql in ("SELECT * FROM registrar.idea", "SELECT * FROM registrar.thesis_version", "SELECT * FROM registrar.draft"):
        with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(sql)
    with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
        c.execute("CREATE VIEW registrar.x AS SELECT 1")


def test_theses_state_events_and_outcome_follow_the_tracking(api):
    d, desk, get = api
    filed(d, desk)
    t = get("/v1/theses/th-idea-1")[1]["thesis"]
    assert t["state"] == "published" and t["ticker"] == "XYZ" and t["origin"] == "system" and t["status"] == "analysis_not_advice"
    track(d, H.FakePrices(H.market()))
    assert get("/v1/theses/th-idea-1")[1]["thesis"]["state"] == "tp_hit"
    ev = get("/v1/theses/th-idea-1/events")[1]["events"]
    assert [e["kind"] for e in ev] == ["filed", "published", "entry_triggered", "tp_hit"] and "bundle_sha256" not in json.dumps(ev)
    o = get("/v1/theses/th-idea-1/outcome")[1]["outcome"]
    assert o["status"] == "closed" and o["excess_pct"] == "5.000000" and o["realized_return_pct"] == "10.000000"
    assert get("/v1/theses/th-idea-1/events?limit=2")[1]["next_after"] == ev[1]["event_id"]


def test_paging_by_after(api):
    d, desk, get = api
    configure(d)
    for i in range(3):
        H.write(desk, H.make(idea_id=f"i{i}"), name=f"f{i}")
    run_ingest(d, desk)
    s, p1 = get("/v1/theses?limit=2")
    s, p2 = get(f"/v1/theses?limit=2&after={p1['next_after']}")
    assert [t["thesis_id"] for t in p1["theses"] + p2["theses"]] == ["th-i0", "th-i1", "th-i2"] and p2["next_after"] is None


def test_stats_refuse_then_suppress_then_show(api):
    d, desk, get = api
    filed(d, desk)
    track(d, H.FakePrices(H.market()))
    assert get("/v1/stats")[0] == 503
    hub_settings.set_value(d["OWNER"], "min_sample_size", "2")
    s, b = get("/v1/stats")
    assert s == 200
    cell = next(c for c in b["grades"] if c["horizon"] == "5_sessions")
    assert cell["n"] == 1 and cell["suppressed"] is True and cell["mean_excess_pct"] is None
    hub_settings.set_value(d["OWNER"], "min_sample_size", "1")
    b = get("/v1/stats")[1]
    cell = next(c for c in b["grades"] if c["horizon"] == "5_sessions")
    assert not cell["suppressed"] and cell["mean_excess_pct"] == "9.900990" and cell["interval"] is None and cell["interval_unset"]
    assert b["outcomes"][0]["barriers"] == {"tp_hit": 1}


def test_stats_count_submitter_grades_without_ticker(api):
    d, desk, get = api
    two_ideas(d, desk)
    track(d, H.FakePrices({**H.market(), "HIDE": H.market()["XYZ"]}))
    hub_settings.set_value(d["OWNER"], "min_sample_size", "1")
    b = get("/v1/stats")[1]
    user = next(c for c in b["grades"] if c["source"] == "user" and c["horizon"] == "5_sessions")
    assert user["n"] == 1 and user["submitter_rows"] == 1 and "HIDE" not in json.dumps(b)


def test_gate_route_shows_the_latest_snapshot(api):
    d, desk, get = api
    assert get("/v1/gate")[1]["gates"] == []
    hub_gate.snapshot(d["TRACKER"], now=H.NOW)
    s, b = get("/v1/gate")
    assert b["state"] == "closed: unset" and b["gates"][0]["report"]["missing"]


def test_end_to_end_over_http_with_the_cli_token(hub, monkeypatch, capsys, tmp_path):
    d, desk = hub
    filed(d, desk)
    monkeypatch.setenv("REGISTRAR_DSN", d["APP"])
    monkeypatch.setenv("REGISTRAR_RO_DSN", d["RO"])
    assert main(["--plane", "hub", "token", "create", "desk-reader", "--ttl", "30d"]) == 0
    token = next(w for w in capsys.readouterr().out.split() if w.startswith("rg_"))
    app = hub_api.HubApp(hub_api.Ctx(repo=hub_repo.PgRepo(d["RO"]), auth_db=hub_auth_path(), clock=clock))
    srv = hub_api.make_server(app.ctx, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/theses", headers={"Authorization": f"Bearer {token}"})
        assert json.load(urllib.request.urlopen(req, timeout=5))["theses"][0]["thesis_id"] == "th-idea-1"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/theses", timeout=5)
        assert e.value.code == 401
    finally:
        srv.shutdown()
        srv.server_close()


def hub_auth_path():
    from registrar import config
    return config.home() / "secrets" / "api-auth.db"


def test_received_at_in_the_listing_is_the_hub_ingest_stamp(api):
    d, desk, get = api
    two_ideas(d, desk)
    stamp = q(d["RO"], "SELECT received_at FROM registrar.public_idea WHERE idea_id = 'pub'")[0][0]
    t = get("/v1/theses")[1]["theses"][0]
    assert datetime.fromisoformat(t["received_at"]) == stamp


def test_theses_optional_params_return_200(api):
    """Regression for D76: optional params bind untyped NULLs, rejected unless cast."""
    d, desk, get = api
    filed(d, desk)
    assert get("/v1/theses")[0] == 200
    assert get("/v1/theses?status=published")[0] == 200
    assert get("/v1/theses?origin=system")[0] == 200
    assert get("/v1/theses?ticker=XYZ")[0] == 200
    assert get("/v1/theses?since=2026-01-01T00:00:00Z")[0] == 200
    assert get("/v1/theses?ticker=XYZ&since=2026-01-01T00:00:00Z")[0] == 200
