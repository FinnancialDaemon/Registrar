"""The transactional outbox on a real Postgres: written in the same transaction as the thesis event, append-only, drained by the relay."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from psycopg import errors

from conftest import connect
from registrar import clock, hub_relay
from registrar.cli import main

import hub_helpers as H
from test_hub_pg import configure, events, filed, hub, q, run_ingest, track   # noqa: F401

pytestmark = pytest.mark.postgres
REGISTRY = {"thesis_published": {"thesis_id", "horizon", "origin", "url"}, "thesis_updated": {"thesis_id", "move", "price", "url"}}


def outbox(d):
    return q(d["OWNER"], "SELECT id, kind, subject, ref, payload FROM registrar.outbox ORDER BY id")


def test_a_published_thesis_writes_its_outbox_row_in_the_same_transaction(hub):
    d, desk = hub
    filed(d, desk)
    rows = outbox(d)
    assert [(r[1], r[2], r[3]) for r in rows] == [("thesis_published", "XYZ", "th-idea-1")]
    assert rows[0][4] == {"thesis_id": "th-idea-1", "horizon": "SWING", "origin": "system", "url": "/v1/theses/th-idea-1"}
    assert q(d["OWNER"], "SELECT kind FROM registrar.thesis_event WHERE kind = 'published'") == [("published",)]


def test_if_the_outbox_row_cannot_be_written_the_thesis_is_not_stored(hub):
    d, desk = hub
    configure(d)
    with connect(d["FILER"]) as c:       # a clashing row: the transaction of ingest must roll back as a whole
        c.execute("INSERT INTO registrar.outbox (kind, subject, ref, event_time, payload) VALUES ('thesis_published', 'XYZ', 'th-idea-1', now(), '{}')")
    H.write(desk, H.make())
    assert [x.result for x in run_ingest(d, desk)] == ["rejected:conflict"]
    assert q(d["OWNER"], "SELECT count(*) FROM registrar.idea") == [(0,)] and q(d["OWNER"], "SELECT count(*) FROM registrar.thesis_event") == [(0,)]


def test_unapproved_and_submitter_bundles_write_no_outbox_row(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(idea_id="rej", verdict="reject"), name="a")
    H.write(desk, H.make(idea_id="sub", origin="user", visibility="submitter", verdict="reject", symbol="HIDE"), name="b")
    H.write(desk, H.make(idea_id="nothesis", thesis=False, verdict=None), name="c")
    assert sorted(x.result for x in run_ingest(d, desk)) == ["ingested"] * 3
    assert outbox(d) == []


def test_tracking_moves_of_a_published_thesis_are_announced_once(hub):
    d, desk = hub
    filed(d, desk)
    track(d, H.FakePrices(H.market()))
    track(d, H.FakePrices(H.market()))
    rows = outbox(d)
    assert [(r[1], r[3]) for r in rows] == [("thesis_published", "th-idea-1"), ("thesis_updated", "th-idea-1:entry_triggered"), ("thesis_updated", "th-idea-1:tp_hit")]
    assert rows[2][4] == {"thesis_id": "th-idea-1", "move": "tp_hit", "price": "110.000000", "url": "/v1/theses/th-idea-1"}
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)


def test_moves_of_an_unpublished_thesis_are_not_announced(hub):
    d, desk = hub
    configure(d)
    H.write(desk, H.make(idea_id="rej", verdict="reject"))
    run_ingest(d, desk)
    track(d, H.FakePrices(H.market()))
    assert events(d) and outbox(d) == []


def test_an_expired_unfilled_move_has_no_price_key(hub):
    d, desk = hub
    filed(d, desk)
    never = {d_: ("120", "121", "119", "120") for d_ in H.WEEKDAYS}            # never trades down to the entry
    track(d, H.FakePrices(H.market(xyz=never)))
    last = outbox(d)[-1]
    assert last[3] == "th-idea-1:expired_unfilled" and "price" not in last[4]


def test_payloads_hold_only_registered_keys_and_no_model_text_or_submitter_field(hub):
    d, desk = hub
    filed(d, desk)
    track(d, H.FakePrices(H.market()))
    for _, kind, subject, ref, payload in outbox(d):
        assert set(payload) <= REGISTRY[kind]
        assert all(isinstance(v, str) for v in payload.values())
        assert "model text" not in json.dumps(payload) and "model note" not in json.dumps(payload)


def test_outbox_is_append_only_unreadable_by_the_reader_and_done_rows_are_too(hub):
    d, desk = hub
    filed(d, desk)
    with connect(d["TRACKER"]) as c:
        c.execute("INSERT INTO registrar.outbox_done (outbox_id, outcome) SELECT id, 'delivered' FROM registrar.outbox")
    for t in ("outbox", "outbox_done"):
        for sql in (f"UPDATE registrar.{t} SET outbox_id = outbox_id" if t == "outbox_done" else f"UPDATE registrar.{t} SET kind = kind", f"DELETE FROM registrar.{t}", f"TRUNCATE registrar.{t}"):
            with connect(d["OWNER"]) as c, pytest.raises(errors.Error):
                c.execute(sql)
            for role in ("FILER", "TRACKER"):
                with connect(d[role]) as c, pytest.raises(errors.Error):
                    c.execute(sql)
        with connect(d["RO"]) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(f"SELECT * FROM registrar.{t}")


class Receiver:
    def __init__(self):
        self.status, self.posts, self.reject = 200, [], set()
        me = self

        class H_(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                facts = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["events"]
                code = 422 if any(f["ref"] in me.reject for f in facts) else me.status
                me.posts.append((code, [f["ref"] for f in facts]))
                self.send_response(code)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H_)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"


def test_relay_drains_the_real_outbox_in_order_and_survives_the_receiver_being_down(hub, tmp_path):
    d, desk = hub
    filed(d, desk)
    track(d, H.FakePrices(H.market()))
    rcv = Receiver()
    tok = tmp_path / "eh.token"
    tok.write_text("eh_x_y\n")
    os.chmod(tok, 0o600)
    store = hub_relay.PgOutbox(d["TRACKER"])
    r = hub_relay.Relay(store, clock, url=rcv.url, token_file=str(tok), rng=lambda: 0.0)
    rcv.status = 503
    assert r.step() == 1.0 and q(d["OWNER"], "SELECT count(*) FROM registrar.outbox_done") == [(0,)]
    rcv.status = 200
    rcv.reject = {"th-idea-1:entry_triggered"}
    r.step()
    assert q(d["OWNER"], "SELECT o.ref, x.outcome, x.detail FROM registrar.outbox o JOIN registrar.outbox_done x ON x.outbox_id = o.id ORDER BY o.id") == [
        ("th-idea-1", "delivered", ""), ("th-idea-1:entry_triggered", "rejected", "http 422"), ("th-idea-1:tp_hit", "delivered", "")]
    assert store.next(10) == []
    rcv.srv.shutdown()
    rcv.srv.server_close()


def test_cli_relay_once(hub, monkeypatch, tmp_path, capsys):
    d, desk = hub
    filed(d, desk)
    rcv = Receiver()
    tok = tmp_path / "eh.token"
    tok.write_text("eh_x_y\n")
    os.chmod(tok, 0o600)
    monkeypatch.setenv("REGISTRAR_TRACKER_DSN", d["TRACKER"])
    monkeypatch.setenv("EVENTHUB_URL", rcv.url)
    monkeypatch.setenv("EVENTHUB_TOKEN_FILE", str(tok))
    assert main(["--plane", "hub", "relay", "--once"]) == 0
    assert rcv.posts == [(200, ["th-idea-1"])] and "eh_x_y" not in capsys.readouterr().out
    rcv.status = 503
    H.write(desk, H.make(idea_id="two"), name="two")
    run_ingest(d, desk)
    assert main(["--plane", "hub", "relay", "--once"]) == 1
    monkeypatch.delenv("EVENTHUB_URL")
    assert main(["--plane", "hub", "relay", "--once"]) == 1          # no url set: refuses and says so
    assert "EVENTHUB_URL" in capsys.readouterr().out
    rcv.srv.shutdown()
    rcv.srv.server_close()
