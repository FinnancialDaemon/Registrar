"""The price-source interface the shadow tracker reads through (injectable: a fake in tests).

Production reads daily bars from DataFeeder over REST (port 8703): `DataFeederSource`, stdlib urllib only, bearer token read
from a file at every call (never argv, never in an error or repr). Same env names as the predictor: DATAFEEDER_URL (default
http://127.0.0.1:8703/v1) and DATAFEEDER_TOKEN_FILE (default <REGISTRAR_HOME>/secrets/datafeeder.token, i.e. ~/.registrar/secrets/datafeeder.token). Written against
DataFeeder's documented contract and a local fake; NOT yet run against the real feeder.

Contract of `PriceSource.series(symbol, start, asof)`:
  * bars: daily regular-session bars (labelling.Bar) from `start` on, in filing-time terms as DataFeeder holds them,
    containing ONLY data known at `asof` (DataFeeder `asof`: ingest_time <= asof). An unknown symbol returns no bars.
  * splits: corporate splits inside the range (labelling.Split).
  * delisted: True when no bar will ever follow the last one.
  * rejected: dates (from `start` on) whose bar is impossible (a price of 0 or less, or open/close outside low..high). They are
    not in `bars`. A caller may go on only if it uses none of them (`registrar.track` refuses unless each is older than the
    reference price).
  * bars_asof: a string stamping what the data was (e.g. the last bar date and the feeder's asof); stored on every result.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import config
from typing import Protocol
from urllib.parse import quote, urlparse

from labelling import LabellingError, bar


@dataclass
class Series:
    bars: list
    splits: list = field(default_factory=list)
    delisted: bool = False
    bars_asof: str = ""
    rejected: list = field(default_factory=list)      # dates of impossible bars left out of `bars`; the tracker decides if they matter


class PriceSource(Protocol):
    def series(self, symbol: str, start: date, asof: datetime) -> Series: ...


RATE_LIMIT_RETRIES = 6      # DataFeeder allows 120 requests per minute per token; a 429 is waited out, never skipped
RATE_LIMIT_WAIT_S = 15.0


def _retry_wait(e) -> float:
    try:
        return min(max(float(e.headers.get("Retry-After")), 1.0), 65.0)
    except (TypeError, ValueError, AttributeError):
        return RATE_LIMIT_WAIT_S


class PriceSourceError(Exception):
    pass


DEFAULT_URL = "http://127.0.0.1:8703/v1"
DEFAULT_TOKEN_FILE = None  # resolved at call time: <REGISTRAR_HOME>/secrets/datafeeder.token
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _utc_text(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class DataFeederSource:
    """DataFeeder REST price source. `series()` asks `GET /bars/{symbol}?timeframe=1d&start=..&asof=..` (true point-in-time:
    each bar as first stored at or before `asof`) and `GET /adjustments?symbol=..` (history rewrites after a split).

    Splits: DataFeeder's bars are split-adjusted and the whole history is rewritten on a split, so one read is on ONE scale and
    `Series.splits` is always empty. If a re-adjustment was detected between `start` and `asof`, the bars may be on a different
    scale than the filed plan prices; that is refused (a skipped version), never guessed. Delisting is unknown to DataFeeder:
    `delisted` is always False. Loopback only over plain HTTP (DataFeeder has no TLS)."""

    def __init__(self, url: str, token_file=None, timeout: float = 30.0, sleep=None):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise PriceSourceError("the DataFeeder URL must be http(s)://host[:port]/v1")
        if u.scheme == "http" and u.hostname not in _LOOPBACK:
            raise PriceSourceError("refusing plain http to a non-loopback DataFeeder (the token would travel in clear)")
        self.url = url.rstrip("/")
        self._token_file = Path(token_file or (config.home() / "secrets" / "datafeeder.token")).expanduser()
        self.timeout = timeout
        self._sleep = sleep or time.sleep

    def __repr__(self):
        return f"DataFeederSource({self.url!r})"

    def _token(self) -> str:
        try:
            tok = self._token_file.read_text().strip()
        except OSError as e:
            raise PriceSourceError(f"cannot read the DataFeeder token file {self._token_file} ({e.__class__.__name__}); "
                                   "set DATAFEEDER_TOKEN_FILE") from None
        if not tok:
            raise PriceSourceError(f"the DataFeeder token file {self._token_file} is empty")
        return tok

    def _get(self, path: str, query: dict, what: str) -> dict:
        qs = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in query.items())
        req = urllib.request.Request(f"{self.url}{path}?{qs}", headers={"Authorization": f"Bearer {self._token()}"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # loopback: no proxy
        body = None
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                with opener.open(req, timeout=self.timeout) as r:
                    body = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < RATE_LIMIT_RETRIES:
                    self._sleep(_retry_wait(e))
                    continue
                hint = " (check the token file: missing, revoked or expired token)" if e.code == 401 else ""
                raise PriceSourceError(f"DataFeeder answered HTTP {e.code} for {what}{hint}") from None
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                raise PriceSourceError(f"DataFeeder unreachable for {what} ({e.__class__.__name__})") from None
            except ValueError:
                raise PriceSourceError(f"DataFeeder sent a reply that is not JSON for {what}") from None
        if not isinstance(body, dict):
            raise PriceSourceError(f"DataFeeder sent an unexpected reply shape for {what}")
        return body

    def series(self, symbol: str, start: date, asof: datetime) -> Series:
        if asof.tzinfo is None:
            raise PriceSourceError("asof must carry a timezone (a point-in-time read needs an exact instant)")
        if not symbol or not symbol.strip():
            raise PriceSourceError("empty symbol")
        asof_s = _utc_text(asof)
        body = self._get(f"/bars/{quote(symbol, safe='')}", {"timeframe": "1d", "start": start.isoformat(), "asof": asof_s}, f"bars of {symbol}")
        if body.get("point_in_time") is not True:
            raise PriceSourceError(f"DataFeeder answered {symbol} without point-in-time data (is it too old to know `asof`?); refusing to use it")
        rows = body.get("bars")
        if not isinstance(rows, list):
            raise PriceSourceError(f"DataFeeder sent no bars list for {symbol}")
        bars, rejected = [], []
        for r in rows:
            try:
                day = date.fromisoformat(str(r["ts"])[:10])
                px = [Decimal(str(r[k])) for k in ("open", "high", "low", "close")]
            except (KeyError, TypeError, ValueError, InvalidOperation):
                raise PriceSourceError(f"DataFeeder sent a malformed bar for {symbol}") from None
            if not all(x.is_finite() for x in px):
                raise PriceSourceError(f"DataFeeder sent a non-finite price for {symbol}")
            if day < start:
                continue
            try:
                bars.append(bar(day, *px))
            except LabellingError:
                rejected.append(day)
        bars.sort(key=lambda b: b.date)
        adj = self._get("/adjustments", {"symbol": symbol}, f"adjustments of {symbol}").get("adjustments")
        if not isinstance(adj, list):
            raise PriceSourceError(f"DataFeeder sent no adjustments list for {symbol}")
        for a in adj:
            try:
                det = datetime.fromisoformat(str(a["detected_at"]).replace("Z", "+00:00"))
                if det.tzinfo is None:
                    det = det.replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                raise PriceSourceError(f"DataFeeder sent a malformed adjustment for {symbol}") from None
            if det.date() >= start and det <= asof:
                raise PriceSourceError(f"{symbol} was re-adjusted (split) by DataFeeder on {det.date()}, after the earliest filing: "
                                       "bars and plan prices may be on different scales; not simulated")
        last = bars[-1].date.isoformat() if bars else "none"
        return Series(bars=bars, splits=[], delisted=False, bars_asof=f"last_bar={last};asof={asof_s};quality={body.get('quality', 'n/a')}",
                      rejected=sorted(rejected))


def default_source() -> PriceSource:
    url = (os.environ.get("DATAFEEDER_URL") or "").strip() or DEFAULT_URL
    tok = (os.environ.get("DATAFEEDER_TOKEN_FILE") or "").strip() or str(config.home() / "secrets" / "datafeeder.token")
    if not Path(tok).expanduser().is_file():
        raise PriceSourceError(f"no DataFeeder token file at {tok}: issue one with DataFeeder's own CLI "
                               "(`datafeeder tokens create NAME --file PATH`) and set DATAFEEDER_TOKEN_FILE; this tool never creates tokens")
    return DataFeederSource(url, tok)
