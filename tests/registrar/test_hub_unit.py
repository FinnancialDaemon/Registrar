"""Registrar-Hub, no database: the plane flag, the Desk bundle's closed schema, the calendar. Tests first (registrar-hub.md section 10)."""
import copy
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import registrar
from registrar import hub_bundle as HB
from registrar import hub_calendar as HC
from registrar import hub_settings as HS
from registrar import migrate as M
from registrar import orders, plane
from registrar.cli import main

import hub_helpers as H

pytestmark = pytest.mark.unit


# ------------------------------------------------------------------------------------------------ plane
def test_plane_resolution_flag_then_env_then_default(monkeypatch):
    monkeypatch.delenv("REGISTRAR_PLANE", raising=False)
    assert plane.resolve(None) == "registrar"
    monkeypatch.setenv("REGISTRAR_PLANE", "hub")
    assert plane.resolve(None) == "hub" and plane.resolve("registrar") == "registrar"
    with pytest.raises(ValueError):
        plane.resolve("workstation")


MONEY = [["order", "list"], ["order", "report", "--thesis", "1", "--kind", "entry", "--side", "buy", "--qty", "1", "--price", "1", "--at", "2026-03-03T15:00:00Z"],
         ["order", "void", "1", "--reason", "x"], ["report", "weekly"], ["gate", "show"], ["filing", "status"], ["filing", "ingest", "--from", "x"],
         ["rules", "show"], ["thesis", "list"], ["track-record"], ["label"]]


@pytest.mark.parametrize("argv", MONEY, ids=lambda a: " ".join(a[:2]))
def test_every_v14_command_is_refused_under_plane_hub(argv, capsys):
    assert main(["--plane", "hub", *argv]) == 1
    assert "refused: plane=hub" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["ingest"], ["settings", "show"]])
def test_hub_only_commands_are_refused_under_plane_registrar(argv, capsys):
    assert main(argv) == 1 and "refused: plane=registrar" in capsys.readouterr().out


def test_bad_plane_is_a_usage_error():
    assert main(["--plane", "workstation", "doctor"]) == 2


def test_instance_keeps_its_v14_meaning_and_is_not_the_plane():
    from registrar.cli import _parser
    ns = _parser().parse_args(["track", "--instance", "an-1"])
    assert ns.instance == "an-1" and ns.plane is None


def test_library_refuses_money_functions_under_hub():
    plane.use("hub")
    with pytest.raises(plane.PlaneRefused):
        orders.report("dsn-never-used", thesis="1", kind="entry", side="buy", qty="1", price="1", at="2026-03-03T15:00:00Z")
    with pytest.raises(plane.PlaneRefused):
        orders.void("dsn-never-used", 1, "x")
    with pytest.raises(plane.PlaneRefused):
        orders.listing("dsn-never-used")


def test_migrations_by_plane():
    hub, reg = {v for v, _, _ in M.available("hub")}, {v for v, _, _ in M.available("registrar")}
    assert 24 not in hub and 24 in reg                # money tables only on the personal plane
    assert {28, 29} <= hub and not {28, 29} & reg                # hub tables only on the hub
    assert 27 in hub and 27 in reg
    assert {v for v, _, _ in M.available()} == reg    # the default is the personal plane
    sql24 = [s for v, _, s in M.available("registrar") if v == 24][0]
    assert "real_fills" in sql24


def test_hub_home_default(monkeypatch):
    from registrar import config
    monkeypatch.delenv("REGISTRAR_HOME", raising=False)
    plane.use("hub")
    assert config.home().name == ".registrar-hub"
    plane.use("registrar")
    assert config.home().name == ".registrar"


def test_settings_have_no_default_and_are_validated():
    assert HS.validate("max_filing_lag_sessions", "3") == "3"
    for bad in ("-1", "1.5", "", "x"):
        with pytest.raises(ValueError):
            HS.validate("max_filing_lag_sessions", bad)
    with pytest.raises(ValueError):
        HS.validate("calendar_symbol", "spy")
    with pytest.raises(ValueError):
        HS.validate("win_rate_floor", "30")          # a number the Hub does not know is not invented here (min_sample_size became a key with the stats, 0030)
    with pytest.raises(HS.SettingMissing, match="max_filing_lag_sessions"):
        raise HS.SettingMissing("max_filing_lag_sessions", "why")


# ------------------------------------------------------------------------------------------------ bundle
def load_validate(b, **kw):
    env = H.envelope(b, **kw)
    data = json.dumps(env, sort_keys=True).encode()
    e, bb = HB.load(data)
    return HB.validate(e, bb)


def rejected(b, code, match=None, **kw):
    with pytest.raises(HB.HubRejected, match=match) as ei:
        load_validate(b, **kw)
    assert ei.value.code == code, str(ei.value)


def test_a_valid_bundle_passes_and_evidence_keeps_the_ref_only():
    p = load_validate(H.make())
    assert p.approved and p.thesis_evidence == [{"ref": "https://server/v1/bars/XYZ"}]
    assert p.idea["origin"] == "system"


def test_a_bundle_without_a_thesis_is_a_discard_or_invalid_draft():
    b = H.make(thesis=False, verdict=None)
    b["drafts"][0]["body"] = {"decision": "DISCARD", "reasons": ["no edge"]}
    assert load_validate(b).approved is False


def test_envelope_checks():
    b = H.make()
    with pytest.raises(HB.HubRejected) as e:
        HB.load(json.dumps(H.envelope(b, bundle_sha256="0" * 64)).encode())
    assert e.value.code == "envelope"
    with pytest.raises(HB.HubRejected) as e:
        HB.load(json.dumps(H.envelope(b, count=2)).encode())
    assert e.value.code == "envelope"
    tampered = H.envelope(b)
    tampered["bundle"]["idea"]["symbol"] = "ABC"          # hash was made before
    with pytest.raises(HB.HubRejected, match="bundle_sha256"):
        HB.load(json.dumps(tampered).encode())
    for raw in (b"not json", b"[]", json.dumps({"envelope": {}, "bundle": {}}).encode()):
        with pytest.raises(HB.HubRejected) as e:
            HB.load(raw)
        assert e.value.code == "envelope"


def test_no_json_float_anywhere():
    text = json.dumps(H.envelope(H.make())).replace('"horizon_sessions": 7', '"horizon_sessions": 7.0')
    with pytest.raises(HB.HubRejected, match="decimal strings") as e:
        HB.load(text.encode())
    assert e.value.code == "envelope"
    import ast
    src = Path(registrar.__file__).parent
    for name in ("hub_bundle", "hub_ingest", "hub_track", "hub_settings", "hub_calendar"):
        tree = ast.parse((src / f"{name}.py").read_text())
        assert not [n for n in ast.walk(tree) if (isinstance(n, ast.Name) and n.id == "float") or (isinstance(n, ast.Constant) and isinstance(n.value, float))], name


def test_unknown_keys_are_rejected_everywhere():
    for path in (("idea",), ("drafts", 0), ("drafts", 0, "body"), ("drafts", 0, "body", "plan"), ("thesis",), ("thesis", "snapshot"), ("verdicts", 0)):
        b = H.make()
        o = b
        for k in path:
            o = o[k]
        o["surprise"] = 1
        rejected(b, "schema", "unknown keys")


@pytest.mark.parametrize("key", ["quote", "token_name", "submission_id", "submitter", "user_id"])
def test_submitter_token_and_quote_keys_never_enter(key):
    b = H.make()
    b["drafts"][0]["body"]["evidence"][0][key] = "x"
    rejected(b, "schema", "never accepted")
    b = H.make()
    b["thesis"]["evidence"][0][key] = "x"
    rejected(b, "schema", "never accepted")


def test_model_supplied_derived_fields_are_rejected():
    for k in ("risk_reward", "expected_profit_pct", "max_risk_pct", "horizon_sessions", "reference_price", "bars_as_of"):
        b = H.make()
        b["drafts"][0]["body"]["plan"][k] = "1"
        b["thesis"]["plan"][k] = "1"
        rejected(b, "derived", "only code may compute")


def test_derived_numbers_are_recomputed_not_trusted():
    for k, v in (("risk_reward", "3.000000"), ("expected_profit_pct", "11.000000"), ("max_risk_pct", "4.000000")):
        b = H.make()
        b["thesis"]["derived"][k] = v
        b["drafts"][0]["validator"]["derived"][k] = v
        rejected(b, "derived", k)
    b = H.make()
    b["thesis"]["derived"]["reference_price"] = "98.00"
    b["drafts"][0]["validator"]["derived"]["reference_price"] = "98.00"
    rejected(b, "derived", "reference_price")
    b = H.make()
    b["drafts"][0]["validator"]["derived"]["risk_reward"] = "9.000000"      # the validator report and the thesis must agree
    rejected(b, "derived", "validator report")


def test_plan_price_order_and_dates():
    for k, v in (("stop_price", "99.5"), ("target_price", "100.5"), ("entry_price", "98")):
        b = H.make()
        b["drafts"][0]["body"]["plan"][k] = v
        b["thesis"]["plan"][k] = v
        rejected(b, "schema", "price order")
    b = H.make()
    for o in (b["drafts"][0]["body"]["plan"], b["thesis"]["plan"]):
        o["entry_valid_until"] = "2026-03-12"
    rejected(b, "schema", "dates")


def test_thesis_must_match_its_draft_and_symbol():
    b = H.make()
    b["thesis"]["plan"]["rationale"] = "other"
    rejected(b, "schema", "differs from the plan of its draft")
    b = H.make()
    b["drafts"][0]["validator"]["valid"] = False
    rejected(b, "schema", "validator passed")
    rejected(H.make(symbol="ABC", idea_id="i2") | {"idea": {**H.make()["idea"], "symbol": "XYZ"}}, "schema", "idea's symbol")


def test_approved_flag_and_visibility_must_agree_with_the_verdicts():
    b = H.make(verdict="reject")
    b["thesis"]["approved"] = True
    rejected(b, "approval")
    rejected(H.make(visibility="submitter"), "visibility", "system idea is public")
    rejected(H.make(origin="user", visibility="public", verdict="reject"), "visibility")
    rejected(H.make(origin="user", visibility="submitter", verdict="approve"), "visibility")
    assert load_validate(H.make(origin="user", visibility="submitter", verdict="reject")).approved is False
    assert load_validate(H.make(origin="user", visibility="public", verdict="approve")).idea["origin"] == "user"


def test_later_round_decides_approval():
    b = H.make(verdict="reject")
    b["verdicts"].append({"verdict_id": "v2", "draft_id": "idea-1-d1", "round": 2, "verdict": "approve", "concerns": []})
    b["thesis"]["approved"] = True
    assert load_validate(b).approved is True


def test_verdict_and_draft_structure():
    b = H.make()
    b["verdicts"][0]["draft_id"] = "nope"
    rejected(b, "schema", "not in the bundle")
    b = H.make()
    b["verdicts"][0]["verdict"] = "maybe"
    rejected(b, "schema")
    b = H.make()
    b["drafts"][0]["n"] = 2
    rejected(b, "schema", "run 1, 2")
    b = H.make()
    b["thesis"]["version"] = 2
    rejected(b, "schema", "must be 1")
    b = H.make()
    b["idea"]["bars_as_of"] = "2026-03-02"
    rejected(b, "schema", "bars_as_of")


def test_recompute_derived_is_decimal_exact():
    from decimal import Decimal as D
    assert HB.recompute_derived(D(100), D(95), D(110)) == {"expected_profit_pct": "10.000000", "max_risk_pct": "5.000000", "risk_reward": "2.000000"}
    assert HB.recompute_derived(D(3), D(2), D(4))["risk_reward"] == "1.000000"
    assert HB.recompute_derived(D(7), D(6), D(8))["expected_profit_pct"] == "14.285714"


def test_hub_bundle_never_reads_a_received_at_claim():
    assert "received_at" not in Path(inspect.getsourcefile(HB)).read_text()      # the Hub stamps it, a bundle cannot carry it
    assert "received_at" not in json.dumps(H.make())


# ------------------------------------------------------------------------------------------------ calendar
def test_calendar_first_session_and_lag():
    cal = HC.Calendar(H.WEEKDAYS)
    t = datetime(2026, 3, 3, 12, 0, tzinfo=timezone.utc)                       # before the open of 03-03 (14:30Z)
    assert cal.first_after(t).isoformat() == "2026-03-03"
    assert cal.first_after(datetime(2026, 3, 3, 14, 30, tzinfo=timezone.utc)).isoformat() == "2026-03-04"      # a session that began at t is not eligible
    asof = datetime(2026, 3, 2, 21, 0, tzinfo=timezone.utc)
    assert cal.lag_sessions(asof, t) == 0
    assert cal.lag_sessions(asof, datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc)) == 4        # 03-03..03-06; 03-09 opens 13:30Z (EDT)


def test_hostile_bundles_are_rejections_never_exceptions():
    """One bad file must not stop the ingest run: every hostile shape is a HubRejected, not a TypeError or a RecursionError."""
    b = H.make()
    b["verdicts"][0]["draft_id"] = ["unhashable"]
    rejected(b, "schema")
    b = H.make()
    b["thesis"]["draft_id"] = {"a": 1}
    rejected(b, "schema")
    b = H.make()
    b["drafts"][0]["body"]["reasons"] = ["lone surrogate \ud800"]
    data = json.dumps({"envelope": {"instance_id": "desk", "count": 3, "bundle_sha256": "0" * 64}, "bundle": b}, ensure_ascii=True).encode()
    with pytest.raises(HB.HubRejected) as e:                                # \ud800 stays an escape in the file: valid JSON, not UTF-8
        HB.load(data)
    assert e.value.code == "envelope"
    with pytest.raises(HB.HubRejected) as e:
        HB.load(b'{"envelope":' + b"[" * 100000 + b"]" * 100000 + b',"bundle":{}}')
    assert e.value.code == "envelope"


@pytest.mark.parametrize("old,new", [("system", "system"), ("user", "user"), ("analyst", "system"), ("earnings_filter", "system")])
def test_legacy_origin_values_map_to_system_or_user(old, new):
    assert HB.map_legacy_origin(old) == new


@pytest.mark.parametrize("bad", ["", "Analyst", "operator", None, 1])
def test_unknown_origin_is_not_mapped(bad):
    with pytest.raises(HB.HubRejected):
        HB.map_legacy_origin(bad)
