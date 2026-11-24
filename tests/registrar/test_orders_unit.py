"""Real-fill validation (registrar.orders.check_fill), pure: no database.

Sides follow the thesis direction, quantities and prices are positive,
times carry a timezone and fall between the freeze and now, an exit
never exceeds the open quantity, and a retry cannot double-count."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from registrar import orders as O
from registrar.cli import main

pytestmark = pytest.mark.unit

FROZEN = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
AT = "2026-11-12T14:35:00Z"


def ok(**kw):
    args = dict(direction="long", frozen_at=FROZEN, now=NOW, kind="entry",
                side="buy", qty="10", price="121.40", at=AT)
    args.update(kw)
    return O.check_fill(**args)


def bad(match, **kw):
    with pytest.raises(O.OrderError, match=match):
        ok(**kw)


def row(kind, qty, voided=False, side=None, price="1", at=None, id=1):
    side = side or ("buy" if kind == "entry" else "sell")
    return {"id": id, "kind": kind, "side": side, "quantity": Decimal(qty),
            "price": Decimal(price), "voided": voided,
            "filled_at": at or datetime(2026, 11, 11, tzinfo=timezone.utc)}


def test_long_entry_is_recorded_as_decimals_in_utc():
    f = ok(fees="1.25", broker="IBKR", note="filled in two clips",
           at="2026-11-12T09:35:00-05:00")
    assert f.quantity == Decimal("10") and f.price == Decimal("121.40")
    assert f.fees == Decimal("1.25") and f.broker == "IBKR"
    assert f.filled_at == datetime(2026, 11, 12, 14, 35, tzinfo=timezone.utc)


@pytest.mark.parametrize("direction,kind,side", [
    ("long", "entry", "buy"), ("long", "exit", "sell"),
    ("short", "entry", "sell"), ("short", "exit", "buy"),
])
def test_sides_follow_the_direction(direction, kind, side):
    rows = [row("entry", "10", side=O.expected_side(direction, "entry"))]
    assert ok(direction=direction, kind=kind, side=side, rows=rows).side \
        == side
    other = "sell" if side == "buy" else "buy"
    bad(f"is a {side}, not a {other}", direction=direction, kind=kind,
        side=other, rows=rows)


@pytest.mark.parametrize("field,value,match", [
    ("qty", "0", "above 0"), ("qty", "-1", "above 0"),
    ("qty", "abc", "not a number"), ("qty", "NaN", "finite"),
    ("qty", "Infinity", "finite"), ("qty", "1.0000001", "6 after"),
    ("price", "0", "above 0"), ("price", "-3", "above 0"),
    ("price", "1e13", "12 digits"),
    ("fees", "-0.01", "0 or more"), ("fees", "x", "not a number"),
])
def test_numbers(field, value, match):
    bad(match, **{field: value})


def test_zero_fees_are_fine():
    assert ok(fees="0").fees == 0


@pytest.mark.parametrize("at,match", [
    ("", "needs a time"), ("yesterday", "ISO-8601"),
    ("2026-11-12T14:35:00", "timezone"), ("2026-11-12", "timezone"),
    ("2026-11-21T00:00:00Z", "future"),
    ("2026-11-10T14:59:59Z", "before the version was frozen"),
])
def test_times(at, match):
    bad(match, at=at)


def test_time_at_the_freeze_is_accepted():
    assert ok(at="2026-11-10T15:00:00Z").filled_at == FROZEN


def test_exit_cannot_exceed_the_open_quantity():
    rows = [row("entry", "10", id=1), row("entry", "5", id=2),
            row("exit", "8", id=3)]
    assert O.open_quantity(rows) == Decimal("7")
    assert ok(kind="exit", side="sell", qty="7", rows=rows).quantity == 7
    bad("exceeds the open quantity 7", kind="exit", side="sell", qty="7.5",
        rows=rows)


def test_voided_rows_do_not_count():
    rows = [row("entry", "10", id=1), row("entry", "5", voided=True, id=2),
            row("exit", "4", voided=True, id=3)]
    assert O.open_quantity(rows) == Decimal("10")
    bad("exceeds", kind="exit", side="sell", qty="11", rows=rows)
    bad("exceeds the open quantity 0", kind="exit", side="sell", qty="1",
        rows=[])


def test_exit_of_a_short_counts_sells_as_entries():
    rows = [row("entry", "3", side="sell"), row("exit", "1", side="buy")]
    assert ok(direction="short", kind="exit", side="buy", qty="2",
              rows=rows).quantity == 2
    bad("exceeds", direction="short", kind="exit", side="buy", qty="3",
        rows=rows)


def test_identical_active_report_is_refused_but_a_voided_one_is_not():
    t = datetime(2026, 11, 12, 14, 35, tzinfo=timezone.utc)
    same = row("entry", "10", price="121.40", at=t, id=9)
    bad("fill 9 already reports this", rows=[same])
    assert ok(rows=[dict(same, voided=True)]).quantity == 10
    assert ok(rows=[dict(same, filled_at=t + timedelta(seconds=1))])


@pytest.mark.parametrize("field,value", [
    ("broker", ""), ("broker", "x" * 101), ("note", "x" * 501),
    ("note", "bad\x07"), ("note", "   "),
])
def test_texts(field, value):
    bad(field, **{field: value})


def test_unknown_kind_side_direction():
    bad("kind", kind="scale")
    bad("side", side="hold")
    bad("direction", direction="flat")


def test_void_reason_required():
    assert O.check_void_reason("typo in price") == "typo in price"
    for r in ("", "  ", "x" * 501, None):
        with pytest.raises(O.OrderError):
            O.check_void_reason(r)


def test_listing_marks_voids():
    base = {"id": 1, "lineage_id": 2, "instance_id": "an-x",
            "source_thesis_id": 3, "version": 1, "subject": "NVDA",
            "kind": "entry", "side": "buy", "quantity": Decimal("10"),
            "price": Decimal("121.4"), "fees": Decimal("0"),
            "filled_at": datetime(2026, 11, 12, 14, 35,
                                  tzinfo=timezone.utc),
            "broker": "IBKR", "note": None, "void_reason": None}
    text = O.format_listing([base, dict(base, id=2, void_reason="typo")])
    lines = text.splitlines()
    assert "fill 1" in lines[0] and "VOIDED" not in lines[0]
    assert "2026-11-12 14:35Z" in lines[0] and "broker IBKR" in lines[0]
    assert "VOIDED: typo" in lines[1]
    assert O.format_listing([]) == "no real fills reported"


@pytest.mark.parametrize("argv", [
    ["order"], ["order", "report", "--thesis", "1"],
    ["order", "report", "--thesis", "1", "--kind", "open", "--side", "buy",
     "--qty", "1", "--price", "1", "--at", AT],
    ["order", "report", "--thesis", "1", "--kind", "entry", "--side",
     "long", "--qty", "1", "--price", "1", "--at", AT],
    ["order", "void", "x", "--reason", "r"], ["order", "void", "1"],
])
def test_cli_usage_errors(argv):
    assert main(argv) == 2


def test_void_needs_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr("registrar.cli._stdin_is_tty", lambda: False)
    assert main(["order", "void", "1", "--reason", "typo"]) == 1
    assert "needs a terminal" in capsys.readouterr().out


class _FakeConn:
    """Records the SQL of one connection (review 2026-11-21)."""

    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def transaction(self):
        return self

    def execute(self, sql, args=()):
        self.log.append((" ".join(sql.split()), tuple(args)))
        res = {"id": 77, "lineage_id": 5} if "voids" not in sql or "INSERT" in sql else None
        return type("R", (), {"fetchone": staticmethod(lambda: res),
                                  "fetchall": staticmethod(lambda: [])})()


def test_void_takes_the_lineage_lock_like_report(monkeypatch):
    # review 2026-11-21: a void of an entry racing an exit report could leave
    # an exit above the open quantity; both now serialise on the lineage lock
    log = []
    monkeypatch.setattr(O.psycopg, "connect", lambda *a, **k: _FakeConn(log))
    assert O.void("dsn", 9, "typo in price") == 77
    sqls = [s for s, _ in log]
    lock = [i for i, s in enumerate(sqls) if "pg_advisory_xact_lock" in s]
    assert lock, sqls
    assert log[lock[0]][1] == (5,)                 # the fill's lineage
    already = [i for i, s in enumerate(sqls) if s.startswith("SELECT 1 FROM registrar.real_fill_voids")]
    insert = [i for i, s in enumerate(sqls) if s.startswith("INSERT")]
    assert lock[0] < already[0] < insert[0]
