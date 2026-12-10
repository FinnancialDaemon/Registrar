"""`registrar report weekly`: the pure formatting and arithmetic
(format_weekly, real_result, group_real) and the read-only construction
of the module. No database."""
import ast
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from registrar import weekly as W
from registrar.cli import main

pytestmark = pytest.mark.unit
MODULE = Path(W.__file__)
NOW = datetime(2026, 11, 21, 22, 0, tzinfo=timezone.utc)


def fill(kind, qty, price, fees="0"):
    return {"kind": kind, "quantity": Decimal(qty), "price": Decimal(price),
            "fees": Decimal(fees)}


def test_real_result_long():
    r = W.real_result([fill("entry", "10", "100", "1"),
                       fill("entry", "10", "110", "1"),
                       fill("exit", "20", "115.5", "2")], "long")
    assert r["avg_entry"] == Decimal("105") and r["avg_exit"] == 115.5
    assert r["open_qty"] == 0 and r["fees"] == 4
    assert r["gross_ret_pct"] == Decimal("10")
    # fees 4 over a closed entry cost of 105 * 20 = 2100
    assert round(r["net_ret_pct"], 6) == round(Decimal(10) -
                                               Decimal(400) / 2100, 6)


def test_real_result_partial_close_charges_only_the_closed_share_of_entry_fees():
    # review 2026-11-21: half of the entry is still open, so only half of its
    # fee belongs to the closed quantity; the exit fee is all closed
    r = W.real_result([fill("entry", "10", "100", "2"),
                       fill("exit", "5", "110", "1")], "long")
    assert r["gross_ret_pct"] == Decimal("10") and r["open_qty"] == 5
    assert r["fees"] == 3                      # all fees paid, as reported
    # closed fees 1 + 2 * 5/10 = 2 over a closed entry cost of 100 * 5 = 500
    assert r["net_ret_pct"] == Decimal("10") - Decimal(200) / 500


def test_real_result_short_and_open_position():
    r = W.real_result([fill("entry", "5", "200"),
                       fill("exit", "2", "190")], "short")
    assert r["gross_ret_pct"] == Decimal("5") and r["open_qty"] == 3
    r = W.real_result([fill("entry", "5", "200")], "long")
    assert r["avg_exit"] is None and r["gross_ret_pct"] is None
    assert r["net_ret_pct"] is None and r["open_qty"] == 5


def test_group_real_by_lineage_and_version():
    base = {"lineage_id": 1, "subject": "NVDA", "version": 2,
            "direction": "long", "version_id": 7, "sim_label": "hit",
            "sim_ret_pct": Decimal("6.1"), "fees": Decimal(0)}
    rows = [dict(base, kind="entry", quantity=Decimal(10), price=1),
            dict(base, kind="exit", quantity=Decimal(10), price=2),
            dict(base, lineage_id=2, version_id=9, kind="entry",
                 quantity=Decimal(1), price=3)]
    g = W.group_real(rows)
    assert [(x["lineage_id"], len(x["fills"])) for x in g] == [(1, 2), (2, 1)]
    assert g[0]["sim_label"] == "hit" and "version_id" not in g[0]["fills"][0]


def data(**kw):
    d = {"days": 7, "now": NOW, "rule_version": 3,
         "open": [{"lineage_id": 4, "subject": "AAPL", "version": 1,
                   "direction": "short", "origin": "user", "status": "open",
                   "entry_date": date(2026, 11, 18),
                   "entry_price": Decimal("210.5"),
                   "mfe_pct": Decimal("1.25"), "mae_pct": Decimal("-0.5")}],
         "graded": [{"lineage_id": 1, "subject": "NVDA", "version": 2,
                     "origin": "analyst", "label": "hit",
                     "barrier": "target", "trade_ret_pct": Decimal("6.1"),
                     "metric_value": Decimal("6.1"), "counted": True},
                    {"lineage_id": 1, "subject": "NVDA", "version": 1,
                     "origin": "analyst", "label": "miss", "barrier": "stop",
                     "trade_ret_pct": Decimal("-3"), "metric_value": None,
                     "counted": False}],
         "lineages": [{"lineage_id": 1, "origin": "analyst",
                       "verdict": "approve", "action": "enter"},
                      {"lineage_id": 4, "origin": "user", "verdict": None,
                       "action": None},
                      {"lineage_id": 5, "origin": "user",
                       "verdict": "reject", "action": "avoid"}],
         "real": [{"lineage_id": 1, "subject": "NVDA", "version": 2,
                   "direction": "long", "sim_label": "hit",
                   "sim_ret_pct": Decimal("6.1"),
                   "fills": [fill("entry", "10", "100", "1"),
                             fill("exit", "10", "105", "1")]}]}
    d.update(kw)
    return d


def test_format_full_report():
    text = W.format_weekly(data())
    assert text.startswith("INFORME SEMANAL  (ultimos 7 dias hasta "
                           "2026-11-21 22:00Z, rule_version 3)")
    assert "no instruccion" in text
    assert ("lineage 4 AAPL v1 short user: estado open, entrada 2026-11-18 "
            "@ 210.5, MFE +1.25%, MAE -0.50%") in text
    assert ("lineage 1 NVDA v2 analyst: hit, barrera target, retorno "
            "+6.10%, metrica +6.10% (contada)") in text
    assert "metrica n/a (no contada)" in text
    assert "R-multiple: n/a" in text
    assert "por origen: analyst 1, user 2  (n=3)" in text
    assert ("por veredicto de Counsel: approve 1, none 1, reject 1  (n=3)"
            in text)
    assert ("por recomendacion (action): avoid 1, enter 1, none 1  (n=3)"
            in text)
    assert "calificadas (7 dias) por origen: analyst 1  (n=1)" in text
    assert ("real entrada 10 @ 100, salida 10 @ 105, abierta 0, "
            "comisiones 2, retorno bruto +5.00%, neto +4.80% | simulado "
            "hit +6.10%") in text
    assert "nunca se mezclan" in text
    order = [text.index(h) for h in (
        "== Operaciones simuladas abiertas ==",
        "== Tesis calificadas en los ultimos 7 dias ==",
        "== Conteos", "== Real frente a simulado ==")]
    assert order == sorted(order)


def test_format_empty_report():
    text = W.format_weekly(data(open=[], graded=[], lineages=[], real=[],
                                rule_version=None, days=14))
    assert "rule_version n/a" in text and "ultimos 14 dias" in text
    assert text.count("(ninguna)") == 2
    assert "por origen: (sin tesis)" in text
    assert "(sin fills reales reportados)" in text
    assert "nunca se mezclan" not in text


def test_module_issues_select_statements_only():
    src = MODULE.read_text()
    literals = [n.value for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    sql = [s for s in literals if re.search(r"\bFROM\b|\bSELECT\b", s)]
    assert sql
    for s in literals:
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|CREATE|"
                             r"ALTER|DROP|GRANT)\b", s), s
    assert "default_transaction_read_only=on" in src
    assert 'RO_ROLE = "registrar_ro"' in src and 'roles.name("ro")' in src


@pytest.mark.parametrize("days", [0, -1, 367])
def test_days_bounds_refused_before_connecting(days):
    with pytest.raises(W.WeeklyError, match="--days"):
        W.weekly("postgresql://unused", days=days)


def test_cli_needs_the_ro_dsn(capsys):
    assert main(["report", "weekly"]) == 1
    assert "REGISTRAR_RO_DSN" in capsys.readouterr().out
    assert main(["report", "weekly", "--days", "x"]) == 2
    assert main(["report"]) == 2
