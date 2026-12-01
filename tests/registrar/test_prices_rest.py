"""The Registrar's DataFeeder REST price source, against a local fake DataFeeder (no real network, no real token)."""
import json
import threading
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from registrar import prices
from registrar.prices import DataFeederSource, PriceSourceError

pytestmark = pytest.mark.unit
SECRET = "df_SECRETTOKENVALUE123"
ASOF = datetime(2026, 11, 12, 21, 30, tzinfo=timezone.utc)


class Fake:
    def __init__(self):
        self.calls = []
        self.routes = {}      # (path) -> (status, body | callable | bytes)
        self.delay = 0.0


@pytest.fixture
def feeder():
    st = Fake()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            st.calls.append({"path": u.path, "raw": self.path, "q": parse_qs(u.query), "auth": self.headers.get("Authorization")})
            if st.delay:
                time.sleep(st.delay)
            status, body = st.routes.get(unquote(u.path), (404, {"code": "not_found"}))
            if callable(body):
                body = body(st.calls[-1])
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st.url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    yield st
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def tokfile(tmp_path):
    p = tmp_path / "df.token"
    p.write_text(SECRET + "\n")
    return p


def bars_body(rows=None, pit=True):
    rows = rows if rows is not None else [
        {"ts": "2026-11-10", "open": 10, "high": 11, "low": 9.5, "close": 10.5, "volume": 100.0, "ingest_time": "x", "source": "cboe"},
        {"ts": "2026-11-11", "open": 10.5, "high": 12, "low": 10, "close": 11.25, "volume": 90.0, "ingest_time": "x", "source": "cboe"}]
    b = {"symbol": "X", "timeframe": "1d", "bars": rows, "quality": "delayed", "as_of": "2026-11-12T21:30:01+00:00"}
    if pit:
        b.update({"asof": "2026-11-12T21:30:00.000000Z", "point_in_time": True})
    return b


def src(feeder, tokfile, **kw):
    return DataFeederSource(feeder.url, tokfile, **kw)


def test_happy_path_bars_decimal_and_asof(feeder, tokfile):
    feeder.routes["/v1/bars/NVDA"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("NVDA", date(2026, 11, 1), ASOF)
    assert [b.date for b in s.bars] == [date(2026, 11, 10), date(2026, 11, 11)]
    assert s.bars[1].close == Decimal("11.25") and isinstance(s.bars[0].open, Decimal)
    assert s.splits == [] and s.delisted is False
    assert "2026-11-11" in s.bars_asof and "2026-11-12T21:30:00Z" in s.bars_asof and "delayed" in s.bars_asof
    call = [c for c in feeder.calls if c["path"] == "/v1/bars/NVDA"][0]
    assert call["q"]["asof"] == ["2026-11-12T21:30:00Z"] and call["q"]["start"] == ["2026-11-01"] and call["q"]["timeframe"] == ["1d"]
    assert call["auth"] == f"Bearer {SECRET}"


def test_asof_is_converted_to_utc(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    from zoneinfo import ZoneInfo
    src(feeder, tokfile).series("X", date(2026, 11, 1), datetime(2026, 11, 12, 16, 30, tzinfo=ZoneInfo("America/New_York")))
    assert feeder.calls[0]["q"]["asof"] == ["2026-11-12T21:30:00Z"]


def test_naive_asof_refused_without_a_call(feeder, tokfile):
    with pytest.raises(PriceSourceError, match="timezone"):
        src(feeder, tokfile).series("X", date(2026, 11, 1), datetime(2026, 11, 12, 21, 30))
    assert feeder.calls == []


def test_symbol_is_url_quoted(feeder, tokfile):
    feeder.routes["/v1/bars/ES:FUT:front"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    src(feeder, tokfile).series("ES:FUT:front", date(2026, 11, 1), ASOF)
    assert feeder.calls[0]["raw"].startswith("/v1/bars/ES%3AFUT%3Afront?")
    with pytest.raises(PriceSourceError):
        src(feeder, tokfile).series("A/../B?x=1", date(2026, 11, 1), ASOF)
    assert not any("x=1" in c["raw"] and c["q"].get("x") for c in feeder.calls)


def test_empty_bars_is_an_unknown_symbol_not_an_error(feeder, tokfile):
    feeder.routes["/v1/bars/ZZZ"] = (200, bars_body([]))
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("ZZZ", date(2026, 11, 1), ASOF)
    assert s.bars == [] and s.delisted is False


def test_bars_are_sorted_and_filtered_to_start(feeder, tokfile):
    rows = [{"ts": "2026-11-11", "open": 2, "high": 3, "low": 1, "close": 2}, {"ts": "2026-10-01", "open": 2, "high": 3, "low": 1, "close": 2},
            {"ts": "2026-11-10", "open": 2, "high": 3, "low": 1, "close": 2}]
    feeder.routes["/v1/bars/X"] = (200, bars_body(rows))
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    assert [b.date for b in s.bars] == [date(2026, 11, 10), date(2026, 11, 11)]


def test_response_without_point_in_time_is_refused(feeder, tokfile):
    """An old feeder ignoring `asof` would leak future data into a point-in-time read."""
    feeder.routes["/v1/bars/X"] = (200, bars_body(pit=False))
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    with pytest.raises(PriceSourceError, match="point-in-time"):
        src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)


def test_rewritten_history_after_start_is_refused(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": [{"symbol": "X", "detected_at": "2026-11-11T14:30:00.000000Z", "ratio": 4.0}]})
    with pytest.raises(PriceSourceError, match="re-adjust"):
        src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    adj = [c for c in feeder.calls if c["path"] == "/v1/adjustments"][0]
    assert adj["q"]["symbol"] == ["X"]


def test_old_or_future_adjustments_are_ignored(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": [
        {"symbol": "X", "detected_at": "2026-09-01T14:30:00.000000Z", "ratio": 4.0},     # before the start: filed on the new scale
        {"symbol": "X", "detected_at": "2026-11-20T14:30:00.000000Z", "ratio": 2.0}]})   # after asof: not known yet
    assert len(src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF).bars) == 2


@pytest.mark.parametrize("status,word", [(401, "401"), (403, "403"), (404, "404"), (422, "422"), (429, "429"), (500, "500"), (503, "503")])
def test_http_errors_are_clear_and_token_free(feeder, tokfile, status, word):
    feeder.routes["/v1/bars/X"] = (status, {"code": "x", "reason": f"echo {SECRET}"})
    with pytest.raises(PriceSourceError) as e:
        src(feeder, tokfile, sleep=lambda s: None).series("X", date(2026, 11, 1), ASOF)
    assert word in str(e.value) and "X" in str(e.value)
    assert SECRET not in str(e.value) and SECRET not in repr(e.value) and "Bearer" not in str(e.value)
    assert SECRET not in "".join(map(str, e.value.args))


def test_401_hint_names_the_token_file_not_the_token(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (401, {"code": "unauthenticated"})
    with pytest.raises(PriceSourceError) as e:
        src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    assert "token" in str(e.value).lower() and SECRET not in str(e.value)


def test_timeout(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.delay = 1.0
    with pytest.raises(PriceSourceError, match="unreachable") as e:
        src(feeder, tokfile, timeout=0.2).series("X", date(2026, 11, 1), ASOF)
    assert SECRET not in str(e.value)


def test_connection_refused(tokfile):
    with pytest.raises(PriceSourceError, match="unreachable") as e:
        DataFeederSource("http://127.0.0.1:9/v1", tokfile, timeout=1).series("X", date(2026, 11, 1), ASOF)
    assert SECRET not in str(e.value)


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"nobars": 1}', b'{"bars": "x"}', b'{"bars": [1]}',
                                  b'{"bars": [{"ts": "2026-11-10"}]}',
                                  b'{"bars": [{"ts": "bad", "open": 1, "high": 1, "low": 1, "close": 1}]}',
                                  b'{"bars": [{"ts": "2026-11-10", "open": "NaN", "high": 1, "low": 1, "close": 1}]}'])
def test_malformed_replies(feeder, tokfile, body):
    feeder.routes["/v1/bars/X"] = (200, body)
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    with pytest.raises(PriceSourceError) as e:
        src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    assert SECRET not in str(e.value)


@pytest.mark.parametrize("wrong", [{"open": 12, "high": 11, "low": 9, "close": 10},      # open above the high
                                   {"open": 1, "high": 1, "low": 5, "close": 1},
                                   {"open": 0, "high": 1, "low": 1, "close": 1}])
def test_an_impossible_bar_is_left_out_and_named(feeder, tokfile, wrong):
    good = bars_body()["bars"][1]
    feeder.routes["/v1/bars/X"] = (200, bars_body([{"ts": "2026-11-10", **wrong}, good]))
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    assert [b.date.isoformat() for b in s.bars] == ["2026-11-11"]
    assert s.rejected == [date(2026, 11, 10)]


def test_an_impossible_bar_before_the_start_is_ignored(feeder, tokfile):
    old = {"ts": "2026-10-01", "open": 12, "high": 11, "low": 9, "close": 10}
    feeder.routes["/v1/bars/X"] = (200, bars_body([old] + bars_body()["bars"]))
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    assert len(s.bars) == 2 and s.rejected == []


def test_malformed_adjustments_reply(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, b"garbage")
    with pytest.raises(PriceSourceError):
        src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)


def test_missing_or_empty_token_file(feeder, tmp_path):
    with pytest.raises(PriceSourceError, match="token file") as e:
        DataFeederSource(feeder.url, tmp_path / "nope.token").series("X", date(2026, 11, 1), ASOF)
    assert feeder.calls == []
    (tmp_path / "empty").write_text("\n")
    with pytest.raises(PriceSourceError, match="empty"):
        DataFeederSource(feeder.url, tmp_path / "empty").series("X", date(2026, 11, 1), ASOF)


def test_repr_never_shows_the_token(feeder, tokfile):
    s = src(feeder, tokfile)
    s.series  # noqa: B018
    assert SECRET not in repr(s) and SECRET not in str(vars(s))


def test_default_source_env(monkeypatch, tokfile):
    monkeypatch.setenv("DATAFEEDER_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("DATAFEEDER_TOKEN_FILE", str(tokfile))
    s = prices.default_source()
    assert isinstance(s, DataFeederSource) and s.url == "http://127.0.0.1:1/v1"


def test_default_source_defaults(monkeypatch, tmp_path):
    monkeypatch.delenv("DATAFEEDER_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DATAFEEDER_TOKEN_FILE", raising=False)
    monkeypatch.delenv("REGISTRAR_HOME", raising=False)
    with pytest.raises(PriceSourceError, match="token file") as e:
        prices.default_source()
    assert ".registrar/secrets/datafeeder.token" in str(e.value)


def test_default_source_refuses_missing_token_file(monkeypatch, tmp_path):
    monkeypatch.setenv("DATAFEEDER_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(PriceSourceError, match="DATAFEEDER_TOKEN_FILE"):
        prices.default_source()


def test_non_loopback_http_url_refused(tokfile):
    with pytest.raises(PriceSourceError, match="loopback"):
        DataFeederSource("http://example.com/v1", tokfile)


def test_track_end_to_end_with_the_rest_source(feeder, tokfile):
    """Series from the REST source feed labelling.simulate unchanged (types line up)."""
    from labelling import Rule  # noqa: F401
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    s = src(feeder, tokfile).series("X", date(2026, 11, 1), ASOF)
    from labelling import Bar
    assert all(isinstance(b, Bar) for b in s.bars)


def test_cli_track_refuses_clearly_when_the_token_file_is_missing(monkeypatch, tmp_path, capsys):
    from registrar.cli import main
    monkeypatch.setenv("DATAFEEDER_TOKEN_FILE", str(tmp_path / "missing"))
    assert main(["track"]) == 1
    out = capsys.readouterr().out
    assert "FAIL: PriceSourceError" in out and "token file" in out


def test_predictor_default_token_path_is_the_registrar_home(monkeypatch, tmp_path):
    from predictor import pit
    monkeypatch.setenv("REGISTRAR_HOME", str(tmp_path / "rh"))
    monkeypatch.delenv("DATAFEEDER_TOKEN_FILE", raising=False)
    monkeypatch.delenv("DATAFEEDER_URL", raising=False)
    seen = {}
    monkeypatch.setattr(pit, "http_fetcher", lambda base, tok, *a, **k: seen.update(tok=str(tok)) or None)
    pit.fetcher_from_env()
    assert seen["tok"] == str(tmp_path / "rh" / "secrets" / "datafeeder.token")


def _flaky_429(feeder, path, times):
    orig = feeder.routes.get
    n = {"k": 0}

    def get(key, default=None):
        v = orig(key, default)
        if key == path:
            n["k"] += 1
            if n["k"] <= times:
                return (429, {"code": "rate_limited"})
        return v
    feeder.routes = type("R", (dict,), {"get": staticmethod(get)})(feeder.routes)


def test_429_is_waited_out_and_retried(feeder, tokfile):
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    feeder.routes["/v1/adjustments"] = (200, {"adjustments": []})
    _flaky_429(feeder, "/v1/bars/X", 2)
    waits = []
    s = src(feeder, tokfile, sleep=waits.append).series("X", date(2026, 11, 1), ASOF)
    assert len(s.bars) == 2 and len(waits) == 2


def test_persistent_429_gives_up_after_the_retry_limit(feeder, tokfile):
    from registrar import prices as pm
    feeder.routes["/v1/bars/X"] = (429, {"code": "rate_limited"})
    waits = []
    with pytest.raises(PriceSourceError, match="429"):
        src(feeder, tokfile, sleep=waits.append).series("X", date(2026, 11, 1), ASOF)
    assert len(waits) == pm.RATE_LIMIT_RETRIES
    assert len([c for c in feeder.calls if c["path"] == "/v1/bars/X"]) == pm.RATE_LIMIT_RETRIES + 1


def test_predictor_fetcher_waits_out_429(feeder, tokfile):
    from predictor import pit
    feeder.routes["/v1/bars/X"] = (200, bars_body())
    _flaky_429(feeder, "/v1/bars/X", 2)
    waits = []
    assert len(pit.http_fetcher(feeder.url, tokfile, sleep=waits.append)("X")) == 2 and len(waits) == 2


def test_predictor_fetcher_gives_up_on_persistent_429(feeder, tokfile):
    from predictor import pit
    feeder.routes["/v1/bars/X"] = (429, {"code": "rate_limited"})
    waits = []
    with pytest.raises(pit.PitError, match="429"):
        pit.http_fetcher(feeder.url, tokfile, sleep=waits.append)("X")
    assert len(waits) == pit.RATE_LIMIT_RETRIES
