"""The ONE reader of the feeders for the Predictor (plan section 3). No other predictor module touches the network.

pit.Source(fetch, seal).bars(symbol, t, mode):
  historic_approx  full history fetched once, filtered by EVENT time (ts <= t), every bar stamped data_quality=event_time_cut
  live_forward     DataFeeder is asked with asof=t (true ingest_time <= t); not cached
`fetch(symbol, asof=None) -> list of DataFeeder bar rows` is injected (tests use a fake); `http_fetcher` is the real one
(REST, bearer token read from a file, never from argv and never put in an error message).
"""
import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote
from bisect import bisect_right
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from .holdout import HoldoutSealed, Seal  # noqa: F401  (re-exported)

HISTORIC, LIVE = "historic_approx", "live_forward"
QUALITY = {HISTORIC: "event_time_cut", LIVE: "point_in_time"}


class PitError(Exception):
    pass


RATE_LIMIT_RETRIES = 6      # DataFeeder allows 120 requests per minute per token; a 429 is waited out, never skipped
RATE_LIMIT_WAIT_S = 15.0


def _retry_wait(e) -> float:
    try:
        return min(max(float(e.headers.get("Retry-After")), 1.0), 65.0)
    except (TypeError, ValueError, AttributeError):
        return RATE_LIMIT_WAIT_S


def http_fetcher(base_url: str, token_file, timeout: float = 30.0, sleep=None):
    import time
    sleep = sleep or time.sleep
    base = base_url.rstrip("/")
    path = Path(token_file).expanduser()

    def fetch(symbol: str, asof: str | None = None) -> list[dict]:
        try:
            token = path.read_text().strip()
        except OSError as e:
            raise PitError(f"cannot read the DataFeeder token file ({e.__class__.__name__})") from None
        url = f"{base}/bars/{quote(symbol, safe='')}?timeframe=1d" + (f"&asof={quote(asof, safe='')}" if asof else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback: no proxy
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                with opener.open(req, timeout=timeout) as r:
                    return json.loads(r.read())["bars"]
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < RATE_LIMIT_RETRIES:
                    sleep(_retry_wait(e))
                    continue
                raise PitError(f"DataFeeder answered HTTP {e.code} for {symbol}") from None
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
                raise PitError(f"DataFeeder unreachable or bad answer for {symbol} ({e.__class__.__name__})") from None

    return fetch


def fetcher_from_env():
    """Defaults for the real machine; env DATAFEEDER_URL and DATAFEEDER_TOKEN_FILE override."""
    base = os.environ.get("DATAFEEDER_URL") or "http://127.0.0.1:8703/v1"
    from registrar import config as _rc
    tok = os.environ.get("DATAFEEDER_TOKEN_FILE") or str(_rc.home() / "secrets" / "datafeeder.token")
    return http_fetcher(base, tok)


def _row(r: dict, quality: str) -> dict:
    return {"ts": date.fromisoformat(str(r["ts"])[:10]), "open": Decimal(str(r["open"])), "high": Decimal(str(r["high"])),
            "low": Decimal(str(r["low"])), "close": Decimal(str(r["close"])), "volume": float(r.get("volume") or 0),
            "data_quality": quality}


def _day(t) -> date:
    return t.date() if isinstance(t, datetime) else t


class Source:
    def __init__(self, fetch, seal: Seal | None = None):
        self._fetch, self.seal = fetch, seal
        self._cache: dict[str, tuple[list, list]] = {}

    def _full(self, symbol: str):
        if symbol not in self._cache:
            rows = [_row(r, QUALITY[HISTORIC]) for r in self._fetch(symbol, None)]
            rows.sort(key=lambda r: r["ts"])
            cap = self.seal.last_open_day() if self.seal else None
            if cap is not None:   # sealed bars are never even held in memory
                rows = [r for r in rows if r["ts"] <= cap]
            self._cache[symbol] = (rows, [r["ts"] for r in rows])
        return self._cache[symbol]

    def series(self, symbol: str, t) -> list[dict]:
        """historic_approx bars with ts <= t (event-time cut)."""
        t = _day(t)
        if self.seal:
            self.seal.check(t, f"read of {symbol}")
        rows, keys = self._full(symbol)
        return rows[:bisect_right(keys, t)]

    def bars(self, symbol: str, t, mode: str) -> list[dict]:
        if mode == HISTORIC:
            return self.series(symbol, t)
        if mode == LIVE:
            if not isinstance(t, datetime) or t.tzinfo is None:
                raise PitError("live_forward needs a timezone-aware datetime")
            if self.seal:
                self.seal.check(t.astimezone(timezone.utc).date(), f"live read of {symbol}")
            asof = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return [r for r in (_row(x, QUALITY[LIVE]) for x in self._fetch(symbol, asof)) if r["ts"] <= t.date()]
        raise PitError(f"unknown replay mode {mode!r}")
