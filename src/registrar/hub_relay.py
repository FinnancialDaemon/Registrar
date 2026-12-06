"""Relay of the Hub's transactional outbox to EventHub (IF-S27), copying DataFeeder's `sink.py` drain pattern.

The outbox rows (`registrar.outbox`, written in the SAME transaction as the thesis event by `ingest` and `track`) are posted oldest first
in batches of at most 100 to `POST <url>/events` with `{"events": [fact, ...]}` and a bearer token (publish token, source `registrar`).
A fact has exactly the five fields the real EventHub accepts (EventHub `store._validate_fact`): kind, subject, ref, event_time, payload;
nothing else is sent. Per answer:
  * 200: the rows are done. The outbox is append-only here (no DELETE for any role), so "done" is an appended row in `outbox_done`
    (outcome `delivered`) instead of the DataFeeder sink's delete; the effect is the same: a done row is never sent again;
  * 400, 413, 422 (a refusal of the content): bisected down to the one fact, which is marked `rejected` (detail `http N`), so one bad fact
    cannot block the rest;
  * 401, 403 (token or scope refused: configuration), 429, any 5xx, a network error or timeout: the rows stay and the relay backs off,
    1 s doubling to 300 s, with 10 % jitter; a success resets it. EventHub down loses nothing; order is preserved because a failed batch is
    retried before any later row is sent.
The URL is plain http on loopback with an explicit port; the token is read from a mode-600 file for each request and is never stored,
logged, printed or put in an error (error text comes from a fixed vocabulary). EventHub dedupes on `ref`, so a crash between the 200 and
the done row only re-sends facts the receiver already knows."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import random
import re
import stat
import threading
from datetime import timezone
from urllib.parse import urlsplit

BATCH = 100
HTTP_TIMEOUT_S = 5.0
BACKOFF_BASE_S, BACKOFF_CAP_S = 1.0, 300.0
MAX_RESPONSE = 65536
TOKEN_MAX = 512
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_PATH = re.compile(r"^(/[A-Za-z0-9._~-]+)*\Z")
_TOKEN = re.compile(r"^[\x21-\x7e]+\Z")


class RelayConfigError(RuntimeError):
    """A relay setting is unusable. The message never holds the token."""


def check_url(url) -> str:
    if not isinstance(url, str) or not url or len(url) > 200 or _CTRL.search(url) or url != url.strip() or " " in url:
        raise RelayConfigError("the EventHub url must be one short line, for example http://127.0.0.1:8704/v1")
    try:
        parts = urlsplit(url)
        port, host = parts.port, parts.hostname
    except ValueError:
        raise RelayConfigError("the EventHub url is not valid") from None
    if parts.scheme != "http":
        raise RelayConfigError("the EventHub url must be plain http on loopback (http://127.0.0.1:PORT/...)")
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise RelayConfigError("the EventHub url must have no user info, query or fragment")
    if not host or not (host == "localhost" or _loopback(host)):
        raise RelayConfigError("the EventHub url host must be loopback (127.0.0.1, ::1 or localhost)")
    if port is None or not 1 <= port <= 65535:
        raise RelayConfigError("the EventHub url needs an explicit port, for example http://127.0.0.1:8704/v1")
    path = parts.path.rstrip("/")
    if not _PATH.match(path):
        raise RelayConfigError("the EventHub url path may contain only letters, digits and . _ ~ -")
    return f"http://{f'[{host}]' if ':' in host else host}:{port}{path}"


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def read_token(path) -> str:
    """The token in the file at `path` (a regular file, mode 600, one printable line). Errors never contain the content."""
    if not isinstance(path, str) or not path:
        raise RelayConfigError("no EventHub token file is set")
    try:
        st = os.stat(path)
    except OSError:
        raise RelayConfigError("the EventHub token file cannot be read (missing?)") from None
    if not stat.S_ISREG(st.st_mode):
        raise RelayConfigError("the EventHub token file is not a regular file")
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise RelayConfigError("the EventHub token file must not be readable by others (chmod 600)")
    try:
        with open(path, "r", encoding="ascii") as f:
            text = f.read(TOKEN_MAX + 8)
    except (OSError, ValueError):
        raise RelayConfigError("the EventHub token file cannot be read as plain text") from None
    token = text.strip()
    if not token or len(token) > TOKEN_MAX or not _TOKEN.match(token):
        raise RelayConfigError("the EventHub token file must hold one token on one line")
    return token


def fact(row: dict) -> dict:
    """The five fields EventHub accepts and no others; event_time as UTC ISO 8601 with a zone."""
    return {"kind": row["kind"], "subject": row["subject"], "ref": row["ref"],
            "event_time": row["event_time"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "payload": row["payload"]}


class Relay:
    """`step()` does one cycle and returns the seconds to wait (0 = more waiting right now). `store.next(n)` gives the oldest pending rows,
    `store.finish(ids, outcome, detail)` marks rows done."""

    def __init__(self, store, clock, *, url, token_file, idle_s=1.0, out=None, rng=random.random):
        self.store, self.clock, self.url, self.token_file, self.idle_s, self._out, self._rng = store, clock, url, token_file, idle_s, out, rng
        self._fails = 0
        self._failing = False

    def step(self) -> float:
        if not self.url:
            self._fails = 0
            return self.idle_s
        rows = self.store.next(BATCH)
        if not rows:
            return self.idle_s
        try:
            base = check_url(self.url)
            token = read_token(self.token_file)
        except RelayConfigError as e:
            return self._fail(str(e))
        if not self._deliver(base, token, rows):
            return self._backoff()
        self._fails = 0
        if self._failing:
            self._failing = False
            self._say("event relay: delivering again")
        return 0.0 if len(rows) == BATCH else self.idle_s

    def _deliver(self, base, token, rows) -> bool:
        """True when every row was taken (stored, known or refused for good); False to retry later."""
        verdict, detail = self._post(base, token, rows)
        if verdict == "ok":
            self.store.finish([r["id"] for r in rows], "delivered")
            return True
        if verdict == "reject":
            if len(rows) == 1:
                self.store.finish([rows[0]["id"]], "rejected", detail)
                return True
            mid = len(rows) // 2
            return self._deliver(base, token, rows[:mid]) and self._deliver(base, token, rows[mid:])
        self._note(detail)
        return False

    @staticmethod
    def _post(base, token, rows):
        body = json.dumps({"events": [fact(r) for r in rows]}).encode()
        parts = urlsplit(base)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=HTTP_TIMEOUT_S)      # no proxy, no redirects
        try:
            conn.request("POST", f"{parts.path}/events", body, {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                                                  "Content-Length": str(len(body)), "Accept": "application/json"})
            resp = conn.getresponse()
            resp.read(MAX_RESPONSE)
            status = resp.status
        except TimeoutError:
            return "retry", "receiver timed out"
        except (OSError, http.client.HTTPException):
            return "retry", "receiver unreachable"
        finally:
            conn.close()
        if status == 200:
            return "ok", ""
        if status in (400, 413, 422):
            return "reject", f"http {status}"
        if status in (401, 403):
            return "retry", f"http {status} (token refused)"
        return "retry", f"http {status}"

    def _note(self, text):
        if not self._failing:
            self._failing = True
            self._say(f"event relay: failing ({text}); facts stay queued")

    def _fail(self, text) -> float:
        self._note(text)
        return self._backoff()

    def _backoff(self) -> float:
        self._fails += 1
        return min(BACKOFF_BASE_S * 2 ** (self._fails - 1), BACKOFF_CAP_S) * (1 + 0.1 * self._rng())

    def _say(self, text):
        if self._out:
            self._out(text)


def run_loop(relay: Relay, stop: threading.Event) -> None:
    """Never raises, never ends before `stop`; an unexpected error is reported by type name only."""
    while not stop.is_set():
        try:
            wait = relay.step()
        except Exception as e:  # noqa: BLE001
            wait = relay._backoff()
            relay._say(f"event relay: internal error ({type(e).__name__})")
        if wait > 0:
            stop.wait(wait)


class PgOutbox:
    """The outbox in the Hub database (registrar_app: INSERT and SELECT only)."""

    def __init__(self, dsn: str):
        self._dsn = dsn

    def next(self, limit: int) -> list[dict]:
        import psycopg
        with psycopg.connect(self._dsn, autocommit=True, connect_timeout=5) as c:
            cur = c.execute("SELECT o.id, o.kind, o.subject, o.ref, o.event_time, o.payload FROM registrar.outbox o "
                            "WHERE NOT EXISTS (SELECT 1 FROM registrar.outbox_done d WHERE d.outbox_id = o.id) ORDER BY o.id LIMIT %s", (limit,))
            names = [d.name for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def finish(self, ids, outcome, detail="") -> None:
        import psycopg
        with psycopg.connect(self._dsn, autocommit=True, connect_timeout=5) as c, c.transaction():
            for i in ids:
                c.execute("INSERT INTO registrar.outbox_done (outbox_id, outcome, detail) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (i, outcome, detail))
