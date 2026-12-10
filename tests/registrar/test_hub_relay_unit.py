"""The relay of the Hub outbox to EventHub (IF-S27), copying the DataFeeder sink pattern: batches of 100, 200 = done, 400/413/422 bisect
to the one bad fact, 401/403/429/5xx/network keep the rows and back off, no row is lost, order is kept, the token never leaks."""
import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from registrar import hub_relay as R

pytestmark = pytest.mark.unit
FACT_KEYS = {"kind", "subject", "ref", "event_time", "payload"}
SECRET = "eh_0123456789abcdef_" + "ab" * 32


class MemStore:
    """What the relay needs of the outbox: oldest-first pending rows, and a way to mark rows done (delivered or rejected)."""

    def __init__(self, n):
        self.rows = [{"id": i, "kind": "thesis_published", "subject": "XYZ", "ref": f"th-{i}", "event_time": datetime(2026, 3, 3, 12, tzinfo=timezone.utc),
                      "payload": {"thesis_id": f"th-{i}", "horizon": "SWING", "origin": "system", "url": f"/v1/theses/th-{i}"}} for i in range(1, n + 1)]
        self.done = {}

    def next(self, limit):
        return [r for r in self.rows if r["id"] not in self.done][:limit]

    def finish(self, ids, outcome, detail=""):
        for i in ids:
            self.done[i] = (outcome, detail)


class Clk:
    def now(self):
        return datetime(2026, 3, 3, 12, tzinfo=timezone.utc)


@pytest.fixture()
def hub(tmp_path):
    st = {"status": 200, "posts": [], "bad": set(), "auth": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            st["auth"].append(self.headers.get("Authorization"))
            facts = body["events"]
            code = st["status"]
            if code == 200 and any(f["ref"] in st["bad"] for f in facts):
                code = 422
            st["posts"].append((code, [f["ref"] for f in facts], [set(f) for f in facts]))
            self.send_response(code)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tok = tmp_path / "eventhub.token"
    tok.write_text(SECRET + "\n")
    os.chmod(tok, 0o600)
    st.update(url=f"http://127.0.0.1:{srv.server_address[1]}/v1", token_file=str(tok), srv=srv)
    yield st
    srv.shutdown()
    srv.server_close()


def relay(hub, store, **kw):
    return R.Relay(store, Clk(), url=hub["url"], token_file=hub["token_file"], rng=lambda: 0.0, **kw)


def test_200_finishes_every_row_in_order_with_facts_of_exactly_five_fields(hub):
    s = MemStore(250)
    r = relay(hub, s)
    waits = [r.step() for _ in range(3)]
    assert waits[0] == 0.0 and waits[1] == 0.0 and waits[2] == r.idle_s
    assert [len(p[1]) for p in hub["posts"]] == [100, 100, 50]
    assert [x for p in hub["posts"] for x in p[1]] == [f"th-{i}" for i in range(1, 251)]
    assert all(k == FACT_KEYS for p in hub["posts"] for k in p[2])
    assert len(s.done) == 250 and {v[0] for v in s.done.values()} == {"delivered"}
    assert set(hub["auth"]) == {f"Bearer {SECRET}"}


def test_a_refused_fact_is_bisected_down_and_the_rest_still_goes(hub):
    s = MemStore(7)
    hub["bad"] = {"th-5"}
    relay(hub, s).step()
    assert s.done[5][0] == "rejected" and "422" in s.done[5][1]
    assert {i: v[0] for i, v in s.done.items() if i != 5} == {i: "delivered" for i in (1, 2, 3, 4, 6, 7)}


@pytest.mark.parametrize("status", [400, 413, 422])
def test_every_content_refusal_ends_in_rejected_rows(hub, status):
    s = MemStore(3)
    hub["status"] = status
    relay(hub, s).step()
    assert {v[0] for v in s.done.values()} == {"rejected"} and len(s.done) == 3


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
def test_auth_and_server_errors_keep_the_rows_and_back_off_doubling(hub, status):
    s = MemStore(3)
    hub["status"] = status
    r = relay(hub, s)
    waits = [r.step() for _ in range(4)]
    assert s.done == {} and waits == [1.0, 2.0, 4.0, 8.0]


def test_backoff_is_capped_and_resets_after_a_success(hub):
    s = MemStore(2)
    hub["status"] = 503
    r = relay(hub, s)
    for _ in range(12):
        w = r.step()
    assert w == 300.0
    hub["status"] = 200
    assert r.step() == r.idle_s and len(s.done) == 2
    hub["status"] = 503
    s.rows.append({**s.rows[0], "id": 3, "ref": "th-3"})
    assert r.step() == 1.0


def test_receiver_down_loses_nothing_and_recovery_delivers_in_order(hub):
    s = MemStore(5)
    srv = hub["srv"]
    url = hub["url"].replace(str(srv.server_address[1]), "1")          # nothing listens on port 1
    r = R.Relay(s, Clk(), url=url, token_file=hub["token_file"], rng=lambda: 0.0)
    assert r.step() == 1.0 and s.done == {}
    relay(hub, s).step()
    assert list(s.done) == [1, 2, 3, 4, 5]


def test_no_url_means_off_and_nothing_is_sent(hub):
    s = MemStore(2)
    r = R.Relay(s, Clk(), url=None, token_file=hub["token_file"], rng=lambda: 0.0)
    assert r.step() == r.idle_s and hub["posts"] == [] and s.done == {}


def test_url_must_be_plain_loopback_http_and_the_token_file_private(hub, tmp_path):
    for bad in ("https://127.0.0.1:8704/v1", "http://example.com:8704/v1", "http://127.0.0.1/v1", "http://u:p@127.0.0.1:8704/v1", "http://127.0.0.1:8704/v1?x=1"):
        with pytest.raises(R.RelayConfigError):
            R.check_url(bad)
    assert R.check_url("http://127.0.0.1:8704/v1/") == "http://127.0.0.1:8704/v1"
    loose = tmp_path / "loose.token"
    loose.write_text(SECRET)
    os.chmod(loose, 0o644)
    with pytest.raises(R.RelayConfigError, match="chmod 600"):
        R.read_token(str(loose))
    s = MemStore(1)
    r = R.Relay(s, Clk(), url=hub["url"], token_file=str(loose), rng=lambda: 0.0)
    assert r.step() == 1.0 and hub["posts"] == []          # a loose token file is a failure, rows stay


def test_the_token_never_appears_in_output_or_errors(hub, capsys):
    s = MemStore(2)
    hub["status"] = 401
    out = []
    r = relay(hub, s, out=out.append)
    r.step()
    assert SECRET not in json.dumps(out) and SECRET not in capsys.readouterr().out and "token refused" in "".join(out)


def test_fact_builder_makes_only_the_five_eventhub_fields():
    f = R.fact({"kind": "thesis_updated", "subject": "XYZ", "ref": "th:tp_hit", "event_time": datetime(2026, 3, 4, 21, 0, tzinfo=timezone.utc),
                "payload": {"thesis_id": "th", "move": "tp_hit", "price": "110.000000", "url": "/v1/theses/th"}, "id": 9, "created": 1})
    assert set(f) == FACT_KEYS and f["event_time"] == "2026-03-04T21:00:00Z"
