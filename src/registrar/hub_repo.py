"""The read API's data access: ONLY the `registrar_ro` views (public_* , stats_idea_grade, reader_settings, public_gate_snapshot). The
role has no right on the base tables, so a `visibility='submitter'` row, its ticker and its hash cannot be reached from here by any query.
One short connection per call (the server is threaded); psycopg errors propagate and the API turns them into a generic 500/503."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import psycopg

from . import hub_stats as ST

THESES_SQL = (
    "WITH ev AS (SELECT thesis_id, array_agg(kind ORDER BY event_id) AS kinds, min(event_id) FILTER (WHERE kind = 'filed') AS seq "
    "FROM registrar.public_thesis_event GROUP BY thesis_id) "
    "SELECT t.thesis_id, t.version, i.symbol, i.origin, i.plan_date, i.received_at, t.plan, t.derived, t.snapshot, t.evidence, ev.kinds, ev.seq "
    "FROM registrar.public_thesis_version t JOIN registrar.public_idea i USING (idea_id) JOIN ev USING (thesis_id) ")
COLS = ("thesis_id", "version", "ticker", "origin", "plan_date", "received_at", "plan", "derived", "snapshot", "evidence", "kinds", "seq")


class PgRepo:
    def __init__(self, ro_dsn: str):
        self._dsn = ro_dsn

    def _conn(self):
        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=5)

    def ping(self):
        with self._conn() as c:
            c.execute("SELECT 1 FROM registrar.reader_settings LIMIT 1")

    def theses(self, after: int, origin: str | None = None, status: str | None = None,
               ticker: str | None = None, since=None) -> list[dict]:
        # `status` is derived from event kinds (state_of) and is applied by the API layer; ticker/since
        # filter on stored columns here. `after` pages on the filed-event cursor (ev.seq).
        with self._conn() as c:
            rows = c.execute(THESES_SQL + "WHERE ev.seq > %s AND (%s::text IS NULL OR i.origin = %s) "
                                           "AND (%s::text IS NULL OR i.symbol = %s) "
                                           "AND (%s::timestamptz IS NULL OR i.received_at >= %s) "
                                           "ORDER BY ev.seq",
                             (after, origin, origin, ticker, ticker, since, since)).fetchall()
        return [dict(zip(COLS, r)) for r in rows]

    def thesis(self, thesis_id: str) -> dict | None:
        with self._conn() as c:
            r = c.execute(THESES_SQL + "WHERE t.thesis_id = %s", (thesis_id,)).fetchone()
        return dict(zip(COLS, r)) if r else None

    def events(self, thesis_id: str, after: int, limit: int) -> list[dict] | None:
        with self._conn() as c:
            if not c.execute("SELECT 1 FROM registrar.public_thesis_version WHERE thesis_id = %s", (thesis_id,)).fetchone():
                return None
            rows = c.execute("SELECT event_id, kind, at, detail FROM registrar.public_thesis_event WHERE thesis_id = %s AND event_id > %s "
                             "ORDER BY event_id LIMIT %s", (thesis_id, after, limit + 1)).fetchall()
        return [dict(zip(("event_id", "kind", "at", "detail"), r)) for r in rows]

    def outcome(self, thesis_id: str) -> dict | None:
        with self._conn() as c:
            cur = c.execute("SELECT thesis_id, as_of, rule_version, status, realized_return_pct, r_multiple, mfe_pct, mae_pct, excess_pct, \"window\" "
                            "FROM registrar.public_outcome WHERE thesis_id = %s ORDER BY as_of DESC LIMIT 1", (thesis_id,))
            r = cur.fetchone()
            names = [d.name for d in cur.description]
        return dict(zip(names, r)) if r else None

    def settings(self) -> dict:
        with self._conn() as c:
            return dict(c.execute("SELECT key, value FROM registrar.reader_settings").fetchall())

    def stats_rows(self):
        with self._conn() as c:
            grades = [ST.GradeRow(o, v, h, Decimal(e), a) for o, v, h, e, a in
                      c.execute("SELECT origin, visibility, horizon, excess_pct, as_of FROM registrar.stats_idea_grade")]
            outs = [ST.OutcomeRow(o, None if ex is None else Decimal(ex), None if r is None else Decimal(r), b, date.fromisoformat(d)) for o, ex, r, b, d in c.execute(
                "SELECT i.origin, o.excess_pct, o.r_multiple, b.kind, e.detail->>'date' FROM registrar.public_outcome o "
                "JOIN registrar.public_thesis_version t USING (thesis_id) JOIN registrar.public_idea i USING (idea_id) "
                "JOIN registrar.public_thesis_event p ON p.thesis_id = o.thesis_id AND p.kind = 'published' "
                "JOIN registrar.public_thesis_event e ON e.thesis_id = o.thesis_id AND e.kind = 'entry_triggered' "
                "JOIN registrar.public_thesis_event b ON b.thesis_id = o.thesis_id AND b.kind IN ('tp_hit', 'sl_hit', 'time_stop') "
                "WHERE o.status = 'closed'")]
        return grades, outs

    def gates(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT DISTINCT ON (horizon) horizon, at, state, report FROM registrar.public_gate_snapshot ORDER BY horizon, id DESC").fetchall()
        return [{"horizon": h, "at": at, "state": s, "report": r} for h, at, s, r in rows]
