"""Trial log, splits, holdout log, predictions. MemoryStore (tests, dry runs) and PgStore (predictor_app role) share one API."""
from datetime import date, datetime, timezone


class HoldoutAlreadyOpened(Exception):
    pass


def _check_reason(reason: str):
    if not (reason or "").strip():
        raise ValueError("a reason is required")


_ALREADY = ("the holdout was already opened for {pid} {version} code {c} params {p}. There is ONE sealed window and it cannot be "
            "replaced: opening it again for changed code or params is another look at the same window, not a fresh test "
            "(`holdout open ... --i-know-this-is-another-peek`)")
REPORT_SOURCES = {"replay": "replay", "walkforward_test": "walkforward_oos"}   # train-window runs never enter a report


class MemoryStore:
    def __init__(self):
        self._trials, self._splits, self._log, self._runs, self._holdout = [], [], [], [], None

    def log_trial(self, rec: dict) -> int:
        self._trials.append({**rec, "id": len(self._trials) + 1})
        return len(self._trials)

    def trials(self, predictor_id=None, version=None) -> list[dict]:
        return [t for t in self._trials if predictor_id in (None, t["predictor_id"]) and version in (None, t["version"])]

    def trial_count(self, predictor_id=None, version=None) -> int:
        return len(self.trials(predictor_id, version))

    def save_run(self, kind: str, params: dict, predictions: list[dict]) -> int:
        self._runs.append((kind, params, predictions))
        return len(self._runs)

    def report_predictions(self) -> list[dict]:
        return [{**p, "run_id": i + 1, "source": REPORT_SOURCES[k]} for i, (k, _, ps) in enumerate(self._runs)
                if k in REPORT_SOURCES for p in ps]

    def save_splits(self, set_name: str, rows: list[dict]) -> None:
        have = {(s["set_name"], s["kind"], s["window_idx"]) for s in self._splits}
        for r in rows:
            if (set_name, r["kind"], r["window_idx"]) not in have:
                self._splits.append({"set_name": set_name, **r})

    def splits(self) -> list[dict]:
        return list(self._splits)

    def ensure_holdout(self, start: date, end: date) -> None:
        if self._holdout is None:
            self._holdout = (start, end)
        elif self._holdout != (start, end):
            raise ValueError(f"a sealed holdout {self._holdout[0]}..{self._holdout[1]} already exists and is immutable")

    def holdout(self):
        return self._holdout

    def holdout_opened(self, pid: str, version: str, code_hash: str, params_hash: str) -> bool:
        return any((l["predictor_id"], l["version"], l["code_hash"], l["params_hash"]) == (pid, version, code_hash, params_hash)
                   for l in self._log)

    def open_holdout(self, pid: str, version: str, code_hash: str, params_hash: str, reason: str, who: str) -> None:
        _check_reason(reason)
        if self.holdout_opened(pid, version, code_hash, params_hash):
            raise HoldoutAlreadyOpened(_ALREADY.format(pid=pid, version=version, c=code_hash[:10], p=params_hash[:10]))
        self._log.append({"id": len(self._log) + 1, "predictor_id": pid, "version": version, "code_hash": code_hash,
                          "params_hash": params_hash, "reason": reason.strip(), "opened_by": who,
                          "ingest_time": datetime.now(timezone.utc)})

    def holdout_log(self) -> list[dict]:
        return list(self._log)

    def holdout_opens(self) -> int:
        """How many times the (single) sealed window has been opened, legacy NULL-hash rows included."""
        return len(self._log)


class PgStore:
    def __init__(self, dsn: str):
        self._dsn = dsn

    def _c(self):
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(self._dsn, autocommit=True, row_factory=dict_row)

    def log_trial(self, rec: dict) -> int:
        from psycopg.types.json import Jsonb
        with self._c() as c:
            return c.execute(
                "INSERT INTO predictor.trials (predictor_id, version, params_hash, code_hash, params, kind, universe_hash,"
                " window_start, window_end, result) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (rec["predictor_id"], rec["version"], rec["params_hash"], rec["code_hash"], Jsonb(rec["params"]),
                 rec["kind"], rec["universe_hash"], rec["window_start"], rec["window_end"],
                 Jsonb(rec.get("result", {})))).fetchone()["id"]

    def trials(self, predictor_id=None, version=None) -> list[dict]:
        with self._c() as c:
            return c.execute("SELECT * FROM predictor.trials WHERE (%s::text IS NULL OR predictor_id=%s)"
                             " AND (%s::text IS NULL OR version=%s) ORDER BY id",
                             (predictor_id, predictor_id, version, version)).fetchall()

    def trial_count(self, predictor_id=None, version=None) -> int:
        return len(self.trials(predictor_id, version))

    def save_run(self, kind: str, params: dict, predictions: list[dict]) -> int:
        from psycopg.types.json import Jsonb
        with self._c() as c, c.transaction():
            rid = c.execute("INSERT INTO predictor.runs (kind, params) VALUES (%s,%s) RETURNING id",
                            (kind, Jsonb(params))).fetchone()["id"]
            for p in predictions:
                c.execute(
                    "INSERT INTO predictor.predictions (run_id, predictor_id, version, params_hash, code_hash, symbol,"
                    " event_time, replay_mode, data_quality, thesis, outcome, rule_version)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (rid, p["predictor_id"], p["version"], p["params_hash"], p["code_hash"], p["symbol"], p["event_time"],
                     p["replay_mode"], p["data_quality"], Jsonb(p["thesis"]), Jsonb(p["outcome"]),
                     p["outcome"].get("rule_version")))
            return rid

    def report_predictions(self) -> list[dict]:
        with self._c() as c:
            rows = c.execute(
                "SELECT p.run_id, r.kind, p.predictor_id, p.version, p.params_hash, p.code_hash, p.symbol, p.event_time, p.replay_mode,"
                " p.thesis, p.outcome FROM predictor.predictions p JOIN predictor.runs r ON r.id = p.run_id"
                " WHERE r.kind = ANY(%s) ORDER BY p.run_id, p.id", (list(REPORT_SOURCES),)).fetchall()
        return [{**{k: v for k, v in r.items() if k != "kind"}, "event_time": r["event_time"].isoformat(),
                 "source": REPORT_SOURCES[r["kind"]]} for r in rows]

    def save_splits(self, set_name: str, rows: list[dict]) -> None:
        with self._c() as c:
            for r in rows:
                c.execute("INSERT INTO predictor.splits (set_name, kind, window_idx, start_date, end_date) VALUES (%s,%s,%s,%s,%s)"
                          " ON CONFLICT DO NOTHING", (set_name, r["kind"], r["window_idx"], r["start_date"], r["end_date"]))

    def splits(self) -> list[dict]:
        with self._c() as c:
            return c.execute("SELECT * FROM predictor.splits ORDER BY id").fetchall()

    def holdout(self):
        with self._c() as c:
            r = c.execute("SELECT start_date, end_date FROM predictor.splits WHERE set_name='holdout' AND kind='holdout'"
                          " AND window_idx=0").fetchone()
        return (r["start_date"], r["end_date"]) if r else None

    def ensure_holdout(self, start: date, end: date) -> None:
        if self.holdout() is None:
            self.save_splits("holdout", [{"kind": "holdout", "window_idx": 0, "start_date": start, "end_date": end}])
        if self.holdout() != (start, end):
            h = self.holdout()
            raise ValueError(f"a sealed holdout {h[0]}..{h[1]} already exists and is immutable")

    def holdout_opened(self, pid: str, version: str, code_hash: str, params_hash: str) -> bool:
        with self._c() as c:   # legacy version-keyed rows have NULL hashes and never match
            return c.execute("SELECT 1 FROM predictor.holdout_log WHERE predictor_id=%s AND version=%s AND code_hash=%s"
                             " AND params_hash=%s", (pid, version, code_hash, params_hash)).fetchone() is not None

    def open_holdout(self, pid: str, version: str, code_hash: str, params_hash: str, reason: str, who: str) -> None:
        import psycopg
        _check_reason(reason)
        try:
            with self._c() as c:
                c.execute("INSERT INTO predictor.holdout_log (predictor_id, version, code_hash, params_hash, reason,"
                          " opened_by) VALUES (%s,%s,%s,%s,%s,%s)", (pid, version, code_hash, params_hash, reason.strip(), who))
        except psycopg.errors.UniqueViolation:
            raise HoldoutAlreadyOpened(_ALREADY.format(pid=pid, version=version, c=code_hash[:10], p=params_hash[:10])) from None

    def holdout_log(self) -> list[dict]:
        with self._c() as c:
            return c.execute("SELECT * FROM predictor.holdout_log ORDER BY id").fetchall()

    def holdout_opens(self) -> int:
        """How many times the (single) sealed window has been opened, legacy NULL-hash rows included."""
        with self._c() as c:
            return c.execute("SELECT count(*) AS n FROM predictor.holdout_log").fetchone()["n"]


def make_seal(store, pid: str, version: str, code_hash: str, params_hash: str):
    """opened only when THIS code and params hash was opened (a pass that has no single params hash passes None: sealed)."""
    from .holdout import Seal
    h = store.holdout()
    if not h:
        return None
    return Seal(h[0], h[1], bool(params_hash) and store.holdout_opened(pid, version, code_hash, params_hash))
