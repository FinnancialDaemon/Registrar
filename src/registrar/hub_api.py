"""Registrar-Hub read API, IF-B6 (registrar-hub.md section 8): `GET /v1/health|theses|theses/{id}|theses/{id}/events|theses/{id}/outcome|stats|gate`.

Same shape as the siblings (DataFeeder `api.py`): `HubApp(ctx).handle(method, path, headers, body, client)` is the whole API as a function;
`make_server(ctx)` puts it behind the stdlib ThreadingHTTPServer (no new dependency). Rules no route can bypass:
  * NO write route: every route is GET, anything else is 405; handlers only call the repo's readers;
  * the data comes ONLY through the `registrar_ro` views (public rows; `submitter` rows and their fields do not exist for this process);
  * scope `read` is checked before a handler runs; failed tokens are throttled per (address, token prefix), calls per token; every
    authenticated call is audited (token id, endpoint, status);
  * every response carries `as_of`, `provider`, `quality` and `status: "analysis_not_advice"`; every thesis carries the same status;
    errors are `{code, reason, rule}`; no exception text, path or SQL reaches a client;
  * `limit` is capped at 200 (the answer says the limit applied), `after` pages; unknown parameters are refused;
  * a bind beyond loopback is refused: the proxy (S6) fronts it.
`/v1/stats` refuses (503 not_configured) while `min_sample_size` is unset and suppresses any cell below it; the gate comes from the latest
snapshot the gate job appended."""
from __future__ import annotations

import ipaddress
import json
import re
import threading
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import hub_auth, hub_settings
from . import hub_stats as ST

API_PREFIX = "/v1"
PROVIDER = "registrar-hub"
STATUS = "analysis_not_advice"
SCOPE = "read"
MAX_BODY = 4 * 1024
MAX_LIMIT, DEFAULT_LIMIT = 200, 50
REQUEST_TIMEOUT = 10
RATE_PER_MINUTE = 120
FAILURES_PER_MINUTE = 10
RULE = "registrar-hub request validation"
THESIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,119}\Z")
EVENT_DETAIL_KEYS = ("date", "price", "rule_version")      # the public part of an event's detail (never a bundle hash)
TERMINAL = ("tp_hit", "sl_hit", "time_stop", "expired_unfilled")
# status values the /v1/theses `status` filter accepts: the lifecycle states state_of() can produce,
# plus discarded/rejected which are public per decision 130 (they are not currently stored as thesis
# states, so the filter simply matches nothing for them until they are).
THESIS_STATUSES = ("filed", "published", "entered", "tp_hit", "sl_hit", "time_stop", "expired_unfilled", "discarded", "rejected")
LIST_PLAN_KEYS = ("ticker", "entry_price", "stop_price", "target_price", "entry_valid_until", "time_stop_date")
MODEL_TEXT_FIELDS = ["plan.rationale", "plan.invalidation", "plan.entry_conditions", "plan.exit_conditions"]
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")


class ConfigError(RuntimeError):
    pass


class ApiError(Exception):
    def __init__(self, status: int, code: str, reason: str, rule: str, extra: dict | None = None):
        super().__init__(reason)
        self.status, self.code, self.reason, self.rule, self.extra = status, code, reason, rule, extra or {}

    def body(self) -> dict:
        return {"code": self.code, "reason": self.reason, "rule": self.rule, **self.extra}


def _fail(status, code, reason, rule=RULE, **extra):
    raise ApiError(status, code, reason, rule, extra)


@dataclass
class Response:
    status: int
    body: dict | None = None
    headers: dict = field(default_factory=dict)


class _Window:
    def __init__(self, clock, seconds=60):
        self.clock, self.seconds = clock, seconds
        self._hits: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key):
        edge = self.clock.now() - timedelta(seconds=self.seconds)
        hits = self._hits[key]
        while hits and hits[0] <= edge:
            hits.popleft()
        return hits

    def count(self, key) -> int:
        with self._lock:
            if key not in self._hits:
                return 0
            hits = self._trim(key)
            if not hits:
                del self._hits[key]
            return len(hits)

    def add(self, key) -> int:
        with self._lock:
            hits = self._trim(key)
            hits.append(self.clock.now())
            if len(self._hits) > 4096:
                for k in [k for k in self._hits if k != key and not self._trim(k)]:
                    del self._hits[k]
            return len(hits)


@dataclass
class Ctx:
    """What the API needs, injected: a repo (reads through registrar_ro), the auth database path, the clock."""
    repo: object
    auth_db: object
    clock: object
    rate_per_minute: int = RATE_PER_MINUTE
    failures_per_minute: int = FAILURES_PER_MINUTE


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    handler: str
    scope: str | None
    pattern: re.Pattern = field(default=None, compare=False, repr=False)


def _route(template, handler, scope) -> Route:
    regex = re.sub(r"\{(\w+)\}", lambda m: f"(?P<{m.group(1)}>[^/]+)", template)
    return Route("GET", template, handler, scope, re.compile(f"^{regex}$"))


P = API_PREFIX
ROUTES = (
    _route(f"{P}/health", "health", None),
    _route(f"{P}/theses", "theses", SCOPE),
    _route(f"{P}/theses/{{thesis_id}}", "thesis", SCOPE),
    _route(f"{P}/theses/{{thesis_id}}/events", "events", SCOPE),
    _route(f"{P}/theses/{{thesis_id}}/outcome", "outcome", SCOPE),
    _route(f"{P}/stats", "stats", SCOPE),
    _route(f"{P}/gate", "gate", SCOPE),
)


def _unknown(query, allowed):
    extra = sorted(set(query) - set(allowed))
    if extra:
        _fail(422, "unknown_parameter", f"unknown parameter: {', '.join(extra)}")


def _instant(query, name):
    raw = query.get(name)
    if raw is None:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        dt = None
    if dt is None or dt.tzinfo is None:
        _fail(422, "invalid_field", f"{name} must be an ISO instant with a zone, like 2026-12-01T00:00:00Z")
    return dt


def _paging(query, allowed=()):
    _unknown(query, {"after", "limit", *allowed})
    after, limit = 0, DEFAULT_LIMIT
    if "after" in query:
        if not (query["after"].isascii() and query["after"].isdecimal()) or len(query["after"]) > 15:
            _fail(422, "invalid_field", "after must be a whole number from 0 (the next_after of the previous page)")
        after = int(query["after"])
    if "limit" in query:
        if not (query["limit"].isascii() and query["limit"].isdecimal()) or not 1 <= int(query["limit"]) or len(query["limit"]) > 9:
            _fail(422, "invalid_field", "limit must be a whole number from 1")
        limit = min(int(query["limit"]), MAX_LIMIT)       # capped, not refused (the answer shows the limit applied)
    return after, limit


def state_of(kinds) -> str:
    for k in TERMINAL:
        if k in kinds:
            return k
    if "entry_triggered" in kinds:
        return "entered"
    return "published" if "published" in kinds else "filed"


def _thesis_summary(r) -> dict:
    return {"thesis_id": r["thesis_id"], "version": r["version"], "ticker": r["ticker"], "origin": r["origin"], "plan_date": r["plan_date"],
            "received_at": r["received_at"],
            "state": state_of(r["kinds"]), "published": "published" in r["kinds"], "status": STATUS,
            "plan": {k: r["plan"].get(k) for k in LIST_PLAN_KEYS}, "risk_reward": r["derived"].get("risk_reward")}


def _thesis_detail(r) -> dict:
    return {**_thesis_summary(r), "plan": r["plan"], "derived": r["derived"], "snapshot": r["snapshot"], "evidence": r["evidence"],
            "model_authored_fields": MODEL_TEXT_FIELDS}


def _event(e) -> dict:
    return {"event_id": e["event_id"], "kind": e["kind"], "at": e["at"], "detail": {k: v for k, v in (e["detail"] or {}).items() if k in EVENT_DETAIL_KEYS}}


def _default(o):
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, Decimal):
        return format(o, "f")
    raise TypeError(type(o).__name__)


class HubApp:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self._rate = _Window(ctx.clock)
        self._failures = _Window(ctx.clock)

    @staticmethod
    def route_table() -> list[dict]:
        return [{"method": r.method, "path": r.template, "scope": r.scope} for r in ROUTES]

    def handle(self, method: str, raw_path: str, headers: dict, body: bytes = b"", client: str = "-") -> Response:
        headers = {k.lower(): v for k, v in headers.items()}
        url = urlparse(raw_path)
        query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            route, params = self._match(method, url.path)
            if len(body) > MAX_BODY:
                _fail(413, "body_too_large", f"bodies are limited to {MAX_BODY} bytes", "registrar-hub size limits")
            response = self._run(route, params, query, headers, client)
        except ApiError as e:
            response = Response(e.status, e.body())
            if e.status == 405:
                response.headers["Allow"] = response.body.pop("allow")
        except Exception:  # noqa: BLE001 - no exception text, path or SQL reaches a client
            response = Response(500, {"code": "internal_error", "reason": "internal error", "rule": "-"})
        if response.body is not None:
            body = {"as_of": self.ctx.clock.now().isoformat(), "provider": PROVIDER, "quality": "n/a", "status": STATUS, **response.body}
            response.body = json.loads(json.dumps(body, default=_default))     # plain JSON types from here on (dates and Decimals as text)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    def _match(self, method, path):
        allowed = []
        for route in ROUTES:
            m = route.pattern.match(path)
            if m:
                if route.method == method:
                    return route, {k: unquote(v) for k, v in m.groupdict().items()}
                allowed.append(route.method)
        if allowed:
            _fail(405, "method_not_allowed", f"{method} is not allowed here (the Hub API is read-only)", "registrar-hub routes", allow=", ".join(allowed))
        _fail(404, "not_found", "no such route", "registrar-hub routes")

    def _run(self, route, params, query, headers, client) -> Response:
        if route.scope is None:
            return self._call(route, params, query)
        scheme, _, token = headers.get("authorization", "").partition(" ")
        token = token.strip() if scheme.lower() == "bearer" else ""
        if not token:
            _fail(401, "unauthenticated", "a bearer token is required", "registrar-hub tokens")
        key = f"{client}|{token[:24]}"
        if self._failures.count(key) >= self.ctx.failures_per_minute:
            _fail(429, "too_many_failures", "too many failed attempts with this token; wait a minute", "registrar-hub tokens")
        store = hub_auth.AuthStore(self.ctx.auth_db, self.ctx.clock)
        try:
            endpoint = f"{route.method} {route.template}"
            try:
                info = store.verify(token, SCOPE)
            except hub_auth.AuthError as e:
                msg = str(e)
                if msg.startswith("missing scope"):
                    store.audit_denied(e, endpoint, 403)
                    _fail(403, "forbidden", msg, "registrar-hub tokens")
                if msg not in ("token revoked", "token expired"):
                    self._failures.add(key)
                _fail(401, "unauthenticated", msg, "registrar-hub tokens")
            status = 500
            try:
                if self._rate.add(info.id) > self.ctx.rate_per_minute:
                    _fail(429, "rate_limited", "too many requests for this token; wait a minute", "registrar-hub rate limits")
                response = self._call(route, params, query)
                status = response.status
                return response
            except ApiError as e:
                status = e.status
                raise
            finally:
                store.audit_call(info, endpoint, status)
        finally:
            store.close()

    def _call(self, route, params, query) -> Response:
        out = getattr(self, f"_h_{route.handler}")(params, query)
        return out if isinstance(out, Response) else Response(200, out)

    # ---- handlers --------------------------------------------------------------------------------------
    def _h_health(self, params, query):
        try:
            self.ctx.repo.ping()
        except Exception:  # noqa: BLE001
            _fail(503, "not_ready", "the database is not reachable", "registrar-hub liveness")
        return {"healthy": True}

    def _h_theses(self, params, query):
        after, limit = _paging(query, {"origin", "status", "ticker", "since"})
        origin = query.get("origin")
        if origin is not None and origin not in ("system", "user"):
            _fail(422, "invalid_field", "origin must be system or user")
        status = query.get("status")
        if status is not None and status not in THESIS_STATUSES:
            _fail(422, "invalid_field", "status must be " + ", ".join(THESIS_STATUSES))
        ticker = query.get("ticker")
        if ticker is not None and not TICKER_RE.match(ticker):
            _fail(422, "invalid_field", "ticker must be 1-10 characters: a letter, then "
                  "letters, digits, '.' or '-'")
        since = _instant(query, "since")
        rows = self.ctx.repo.theses(after, origin, status=status, ticker=ticker, since=since)
        if status is not None:
            rows = [r for r in rows if state_of(r["kinds"]) == status]
        more = len(rows) > limit
        rows = rows[:limit]
        return {"theses": [_thesis_summary(r) for r in rows], "limit": limit, "next_after": rows[-1]["seq"] if more else None}

    def _thesis(self, params):
        tid = params["thesis_id"]
        r = self.ctx.repo.thesis(tid) if THESIS_ID_RE.match(tid) else None
        if r is None:
            _fail(404, "not_found", "no such thesis", "registrar-hub resources")
        return r

    def _h_thesis(self, params, query):
        _unknown(query, set())
        return {"thesis": _thesis_detail(self._thesis(params))}

    def _h_events(self, params, query):
        after, limit = _paging(query)
        self._thesis(params)
        rows = self.ctx.repo.events(params["thesis_id"], after, limit)
        if rows is None:
            _fail(404, "not_found", "no such thesis", "registrar-hub resources")
        more = len(rows) > limit
        rows = rows[:limit]
        return {"thesis_id": params["thesis_id"], "events": [_event(e) for e in rows], "limit": limit, "next_after": rows[-1]["event_id"] if more else None}

    def _h_outcome(self, params, query):
        _unknown(query, set())
        self._thesis(params)
        o = self.ctx.repo.outcome(params["thesis_id"])
        if o is None:
            _fail(404, "no_outcome", "this thesis has no outcome yet", "registrar-hub resources")
        return {"outcome": o}

    def _h_stats(self, params, query):
        _unknown(query, set())
        cfg = self.ctx.repo.settings()
        try:
            grades, outcomes = self.ctx.repo.stats_rows()
            return ST.compute(grades, outcomes, cfg)
        except hub_settings.SettingMissing as e:
            _fail(503, "not_configured", f"statistics are refused: {e.key} is not set by the owner (no default exists)", "registrar-hub owner numbers",
                  missing=[e.key])

    def _h_gate(self, params, query):
        _unknown(query, set())
        gates = self.ctx.repo.gates()
        if not gates:
            return {"state": "closed: no snapshot yet", "gates": []}
        return {"state": "open" if all(g["state"] == "open" for g in gates) else gates[0]["state"], "gates": gates}


# ---- HTTP server ---------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "registrar-hub"
    timeout = REQUEST_TIMEOUT

    def log_message(self, fmt, *args):      # headers (and tokens) must never reach a log
        pass

    def _send(self, status, body, headers=None):
        data = json.dumps(body, default=_default, sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            try:
                self._send(500, {"code": "internal_error", "reason": "internal error", "rule": "-"})
            except OSError:
                pass
            self.close_connection = True

    def _dispatch(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            return self._send(400, {"code": "bad_request", "reason": "bad Content-Length", "rule": "registrar-hub size limits"})
        if length > MAX_BODY:
            return self._send(413, {"code": "body_too_large", "reason": f"bodies are limited to {MAX_BODY} bytes", "rule": "registrar-hub size limits"})
        body = self.rfile.read(length) if length else b""
        r = self.server.app.handle(self.command, self.path, dict(self.headers), body, self.client_address[0])
        self._send(r.status, r.body, r.headers)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _dispatch


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Server(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


def make_server(ctx: Ctx, host: str = "127.0.0.1", port: int = 8707) -> ThreadingHTTPServer:
    """Create (not start) the server. Loopback only: the proxy (S6) is the way in from outside."""
    if not _is_loopback(host):
        raise ConfigError(f"refusing to bind {host}: the Hub API is plain HTTP on loopback only (the S6 proxy fronts it)")
    server = _Server((host, port), Handler)
    server.app = HubApp(ctx)
    return server
