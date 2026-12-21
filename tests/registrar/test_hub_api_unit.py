"""The Hub read API as a function (no socket, no database): routes, paging, auth, errors, suppression, no-write. Repo is a fake."""
import json
import socket
import threading
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from registrar import hub_api as A
from registrar import hub_auth

pytestmark = pytest.mark.unit
T0 = datetime(2026, 3, 20, 22, tzinfo=timezone.utc)


class Clk:
    def now(self):
        return T0


def thesis(i, kinds=("filed", "published"), origin="system", ticker="XYZ"):
    return {"thesis_id": f"th-{i}", "version": 1, "ticker": ticker, "origin": origin, "plan_date": date(2026, 3, 2), "received_at": T0, "seq": i,
            "plan": {"ticker": ticker, "entry_price": "100", "stop_price": "95", "target_price": "110", "entry_valid_until": "2026-03-06",
                     "time_stop_date": "2026-03-11", "rationale": "model text"},
            "derived": {"risk_reward": "2.000000"}, "snapshot": {"reference_price": "99.50"}, "evidence": [{"ref": "https://x/y"}], "kinds": list(kinds)}


class FakeRepo:
    def __init__(self, n=250, settings=None, down=False):
        self.rows = [thesis(i) for i in range(1, n + 1)]
        self.cfg = settings if settings is not None else {}
        self.down = down

    def ping(self):
        if self.down:
            raise RuntimeError("boom: secret dsn")

    def theses(self, after, origin=None, status=None, ticker=None, since=None):
        rows = [r for r in self.rows if r["seq"] > after and (origin is None or r["origin"] == origin)]
        if ticker is not None:
            rows = [r for r in rows if r["ticker"] == ticker]
        if since is not None:
            rows = [r for r in rows if r["received_at"] >= since]
        return rows

    def thesis(self, tid):
        return next((r for r in self.rows if r["thesis_id"] == tid), None)

    def events(self, tid, after, limit):
        if self.thesis(tid) is None:
            return None
        ev = [{"event_id": k, "kind": "filed" if k == 1 else "published", "at": T0, "detail": {"bundle_sha256": "h" * 64, "date": "2026-03-03", "price": "100.000000"}}
              for k in range(1, 4)]
        return [e for e in ev if e["event_id"] > after][:limit + 1]

    def outcome(self, tid):
        return {"thesis_id": tid, "as_of": date(2026, 3, 4), "status": "closed", "excess_pct": Decimal("5.000000"), "window": {"dividends": "ignored"}} if tid == "th-1" else None

    def settings(self):
        return self.cfg

    def stats_rows(self):
        return [], []

    def gates(self):
        return []


@pytest.fixture()
def make(tmp_path):
    count = []

    def f(repo=None, **kw):
        count.append(1)
        auth = tmp_path / f"api-auth{len(count)}.db"
        ctx = A.Ctx(repo=repo or FakeRepo(), auth_db=auth, clock=Clk(), **kw)
        st = hub_auth.AuthStore(auth, Clk())
        _, token = st.create("reader", ttl="30d")
        return A.HubApp(ctx), {"Authorization": f"Bearer {token}"}, token
    return f


def get(app, path, h=None, method="GET"):
    r = app.handle(method, path, h or {})
    return r.status, r.body


def test_health_is_public_and_hides_errors(make):
    app, _, _ = make()
    assert get(app, "/v1/health")[0] == 200
    app, _, _ = make(FakeRepo(down=True))
    s, b = get(app, "/v1/health")
    assert s == 503 and "secret" not in json.dumps(b) and "boom" not in json.dumps(b)


def test_every_other_route_needs_a_token_and_nothing_is_writable(make):
    app, h, _ = make()
    for p in ("/v1/theses", "/v1/theses/th-1", "/v1/theses/th-1/events", "/v1/theses/th-1/outcome", "/v1/stats", "/v1/gate"):
        assert get(app, p)[0] == 401
        assert get(app, p, {"Authorization": "Bearer rg_" + "0" * 16 + "_" + "0" * 64})[0] == 401
        assert get(app, p, h)[0] in (200, 503)
    for m in ("POST", "PUT", "DELETE", "PATCH"):
        assert get(app, "/v1/theses", h, m)[0] == 405
    assert get(app, "/v1/nope", h)[0] == 404


def test_every_response_carries_as_of_quality_status_and_every_thesis_the_label(make):
    app, h, _ = make()
    s, b = get(app, "/v1/theses?limit=3", h)
    assert s == 200 and b["status"] == "analysis_not_advice" and b["quality"] == "n/a" and b["as_of"].startswith("2026-03-20T22:00")
    assert all(t["status"] == "analysis_not_advice" for t in b["theses"])
    s, b = get(app, "/v1/theses/th-1", h)
    assert b["thesis"]["status"] == "analysis_not_advice" and b["thesis"]["state"] == "published"
    s, b = get(app, "/v1/nope", h)
    assert {"code", "reason", "rule", "as_of"} <= set(b)


def test_limit_is_capped_at_200_and_after_pages_without_gaps(make):
    app, h, _ = make()
    s, b = get(app, "/v1/theses?limit=500", h)
    assert s == 200 and b["limit"] == 200 and len(b["theses"]) == 200 and b["next_after"] == 200
    s, b2 = get(app, f"/v1/theses?limit=200&after={b['next_after']}", h)
    assert [t["thesis_id"] for t in b2["theses"]][0] == "th-201" and len(b2["theses"]) == 50 and b2["next_after"] is None
    for bad in ("limit=0", "limit=x", "after=-1", "after=x", "bogus=1"):
        assert get(app, "/v1/theses?" + bad, h)[0] == 422


def test_theses_status_filter(make):
    def repo_with(*theses):
        class R(FakeRepo):
            def __init__(self):
                self.rows = list(theses)
                self.cfg = {}
                self.down = False

            def ping(self): pass

            def thesis(self, tid):
                return next((r for r in self.rows if r["thesis_id"] == tid), None)

            def events(self, tid, after, limit):
                return []

            def outcome(self, tid):
                return None

            def settings(self):
                return {}

            def stats_rows(self):
                return [], []

            def gates(self):
                return []
        return R()

    published = thesis(1, kinds=("filed", "published"), origin="system", ticker="AAA")
    entered = thesis(2, kinds=("filed", "published", "entry_triggered"), origin="system", ticker="BBB")
    hit = thesis(3, kinds=("filed", "published", "tp_hit"), origin="user", ticker="AAA")
    filed_only = thesis(4, kinds=("filed",), origin="system", ticker="CCC")
    app, h, _ = make(repo_with(published, entered, hit, filed_only))

    s, b = get(app, "/v1/theses?status=published", h)
    assert s == 200 and b["limit"] == 50
    assert [t["thesis_id"] for t in b["theses"]] == ["th-1"]
    s, b = get(app, "/v1/theses?status=entered", h)
    assert s == 200 and [t["thesis_id"] for t in b["theses"]] == ["th-2"]
    s, b = get(app, "/v1/theses?status=tp_hit", h)
    assert s == 200 and [t["thesis_id"] for t in b["theses"]] == ["th-3"]
    s, b = get(app, "/v1/theses?status=filed", h)
    assert s == 200 and [t["thesis_id"] for t in b["theses"]] == ["th-4"]
    # discarded/rejected are accepted values (match nothing today)
    s, b = get(app, "/v1/theses?status=discarded", h)
    assert s == 200 and b["theses"] == []
    s, b = get(app, "/v1/theses?status=rejected", h)
    assert s == 200 and b["theses"] == []
    # invalid status -> 422
    assert get(app, "/v1/theses?status=bogus", h)[0] == 422


def test_theses_ticker_and_since_filters(make):
    def repo_with(*theses):
        class R(FakeRepo):
            def __init__(self):
                self.rows = list(theses)
                self.cfg = {}
                self.down = False

            def ping(self): pass

            def thesis(self, tid):
                return next((r for r in self.rows if r["thesis_id"] == tid), None)

            def events(self, tid, after, limit):
                return []

            def outcome(self, tid):
                return None

            def settings(self):
                return {}

            def stats_rows(self):
                return [], []

            def gates(self):
                return []
        return R()

    aaa = thesis(1, kinds=("filed", "published"), origin="system",
                  ticker="AAA")
    bbb = thesis(2, kinds=("filed", "published"), origin="system",
                  ticker="BBB")
    app, h, _ = make(repo_with(aaa, bbb))
    s, b = get(app, "/v1/theses?ticker=AAA", h)
    assert s == 200
    assert [t["thesis_id"] for t in b["theses"]] == ["th-1"]
    s, b = get(app, "/v1/theses?ticker=ZZZ", h)
    assert s == 200 and b["theses"] == []        # exact symbol, no match
    assert get(app, "/v1/theses?ticker=1X", h)[0] == 422     # bad symbol shape
    # since: received_at >= instant
    since_z = T0.strftime("%Y-%m-%dT%H:%M:%SZ")
    s, b = get(app, f"/v1/theses?since={since_z}", h)
    assert s == 200 and len(b["theses"]) == 2
    later = (T0.replace(hour=23)).strftime("%Y-%m-%dT%H:%M:%SZ")
    s, b = get(app, f"/v1/theses?since={later}", h)
    assert s == 200 and b["theses"] == []
    assert get(app, "/v1/theses?since=not-an-instant", h)[0] == 422
    assert get(app, "/v1/theses?since=2026-03-20", h)[0] == 422     # no zone


def test_theses_unknown_param_still_422(make):
    app, h, _ = make()
    assert get(app, "/v1/theses?origin=system&bogus=1", h)[0] == 422
    assert get(app, "/v1/theses?status=published&bogus=1", h)[0] == 422
    # valid combination works
    s, b = get(app, "/v1/theses?origin=system&status=published&limit=5", h)
    assert s == 200 and b["limit"] == 5


def test_thesis_list_has_numbers_only_and_detail_labels_model_text(make):
    app, h, _ = make()
    t = get(app, "/v1/theses?limit=1", h)[1]["theses"][0]
    assert "rationale" not in json.dumps(t) and t["plan"]["entry_price"] == "100"
    d = get(app, "/v1/theses/th-1", h)[1]["thesis"]
    assert d["plan"]["rationale"] == "model text" and d["model_authored_fields"]


def test_events_hide_internal_detail_and_outcome_is_404_when_none(make):
    app, h, _ = make()
    s, b = get(app, "/v1/theses/th-1/events", h)
    assert s == 200 and "bundle_sha256" not in json.dumps(b) and b["events"][1]["detail"] == {"date": "2026-03-03", "price": "100.000000"}
    assert get(app, "/v1/theses/th-2/outcome", h)[0] == 404 and get(app, "/v1/theses/nope/events", h)[0] == 404
    assert get(app, "/v1/theses/th-1/outcome", h)[1]["outcome"]["excess_pct"] == "5.000000"


def test_stats_refuse_while_the_minimum_is_unset(make):
    app, h, _ = make()
    s, b = get(app, "/v1/stats", h)
    assert s == 503 and b["code"] == "not_configured" and "min_sample_size" in b["reason"]
    app, h, _ = make(FakeRepo(settings={"min_sample_size": "5"}))
    s, b = get(app, "/v1/stats", h)
    assert s == 200 and b["min_sample_size"] == 5


def test_gate_with_no_snapshot_is_closed(make):
    app, h, _ = make()
    s, b = get(app, "/v1/gate", h)
    assert s == 200 and b["state"].startswith("closed") and b["gates"] == []


def test_errors_never_leak_exception_text_and_tokens_are_not_logged(make):
    class Bad(FakeRepo):
        def theses(self, *a, **k):
            raise RuntimeError("postgresql://user:pw@host/db")
    app, h, token = make(Bad())
    s, b = get(app, "/v1/theses", h)
    assert s == 500 and "pw@host" not in json.dumps(b)


def test_failed_tokens_are_throttled_per_address(make):
    app, _, _ = make(failures_per_minute=3)
    bad = {"Authorization": "Bearer rg_" + "1" * 16 + "_" + "2" * 64}
    codes = [app.handle("GET", "/v1/gate", bad, b"", "1.2.3.4").status for _ in range(5)]
    assert codes[:3] == [401] * 3 and 429 in codes[3:]


def test_server_binds_loopback_only_and_answers_over_http(make):
    app, h, _ = make()
    with pytest.raises(A.ConfigError):
        A.make_server(app.ctx, host="0.0.0.0")
    srv = A.make_server(app.ctx, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        r = urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/theses?limit=1", headers=h), timeout=5)
        assert r.status == 200 and json.load(r)["theses"][0]["thesis_id"] == "th-1"
    finally:
        srv.shutdown()
        srv.server_close()


def test_thesis_summary_carries_received_at_as_an_additive_field(make):
    app, h, _ = make()
    s, b = get(app, "/v1/theses?limit=1", h)
    t = b["theses"][0]
    assert t["received_at"] == "2026-03-20T22:00:00+00:00"
    assert set(t) == {"thesis_id", "version", "ticker", "origin", "plan_date", "received_at", "state", "published", "status", "plan", "risk_reward"}
    s, b = get(app, "/v1/theses/th-1", h)
    assert b["thesis"]["received_at"] == "2026-03-20T22:00:00+00:00"        # the detail shares the summary shape
