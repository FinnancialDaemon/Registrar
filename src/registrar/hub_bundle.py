"""The Desk bundle (IF-S24, `desk-bundle/1`): parse and re-validate against the closed schema. The Desk is not trusted.

File `<run_id>-<n>.bundle.json`: {"envelope": {"instance_id", "count", "bundle_sha256"}, "bundle": {...one candidate...}}.
  bundle_sha256 = sha256 of the canonical JSON (sorted keys, no spaces, UTF-8) of the `bundle` member; count = number of rows in it
  (1 idea + drafts + verdicts + the thesis version if any). PROPOSED format: the Desk side (desk.md section 8) fixes only the envelope.
  bundle = {"schema": "desk-bundle/1",
            "idea": {idea_id, origin system|user, symbol, benchmark, plan_date, bars_as_of, visibility public|submitter},
            "drafts": [{draft_id, n, body: AnalystDraft, validator: ValidatorReport}],
            "verdicts": [{verdict_id, draft_id, round, verdict, concerns: [{severity, text}]}],
            "thesis": null | {thesis_id, version (1), draft_id, plan, derived, snapshot, evidence, approved}}

Rules: unknown keys are rejected everywhere; no JSON float anywhere (money and percentages are decimal strings); keys that name a
submitter or a token, and any evidence `quote`, are rejected wherever they appear; a model-supplied derived field in a draft body is
rejected; derived numbers are recomputed from the plan and must equal the supplied ones (rejected on mismatch, never replaced);
`approved` and `visibility` must agree with the verdicts. `horizon_sessions` needs a calendar through the time stop (a future
date) so it is only checked as a positive integer. Evidence in the stored thesis version is the `ref` only; a `note` is model text
and survives in the draft body, a `quote` is refused."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal

FORMAT = "desk-bundle/1"
ENVELOPE_KEYS = {"instance_id", "count", "bundle_sha256"}
BUNDLE_KEYS = {"schema", "idea", "drafts", "verdicts", "thesis"}
IDEA_KEYS = {"idea_id", "origin", "symbol", "benchmark", "plan_date", "bars_as_of", "visibility"}
DRAFT_KEYS = {"draft_id", "n", "body", "validator"}
VERDICT_KEYS = {"verdict_id", "draft_id", "round", "verdict", "concerns"}
THESIS_KEYS = {"thesis_id", "version", "draft_id", "plan", "derived", "snapshot", "evidence", "approved"}
BODY_KEYS = {"decision", "reasons", "plan", "catalysts", "risks", "evidence"}
PLAN_REQUIRED = {"ticker", "entry_price", "entry_zone", "entry_valid_until", "stop_price", "target_price", "time_stop_date"}
PLAN_TEXT = {"invalidation", "rationale"}
PLAN_LISTS = {"entry_conditions", "exit_conditions"}
PLAN_KEYS = PLAN_REQUIRED | PLAN_TEXT | PLAN_LISTS | {"earnings_window"}
VALIDATOR_KEYS = {"valid", "rules", "derived", "profile_hash", "bars_as_of"}
DERIVED_KEYS = {"expected_profit_pct", "max_risk_pct", "risk_reward", "horizon_sessions", "reference_price", "horizon_grades"}
MODEL_FORBIDDEN = DERIVED_KEYS | {"bars_as_of"}      # never accepted from a model (desk.md section 6)
FORBIDDEN_ANYWHERE = {"quote", "token", "token_name", "submission_id", "submitter", "user", "user_id", "email"}
VERDICTS = ("approve", "require_changes", "reject")
ORIGINS = ("system", "user")
VISIBILITIES = ("public", "submitter")
EARNINGS = ("NONE", "CONTAINED", "UNKNOWN")
ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}\Z")
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")
SHA_RE = re.compile(r"^[0-9a-f]{64}\Z")
AT_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
DATE_RE = re.compile(r"^\d{4}-\d\d-\d\d\Z", re.ASCII)
DEC_RE = re.compile(r"^-?\d{1,12}(\.\d{1,8})?\Z", re.ASCII)
CTX = Context(prec=40)
Q6 = Decimal("0.000001")


class HubRejected(Exception):
    """The bundle is rejected as a whole: nothing of it is stored except a rejection row. `code` is the receipt's reason."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_obj(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _no_float(text):
    raise HubRejected("schema", f"JSON number with a fraction or exponent ({text}): money and percentages are decimal strings")


def _no_const(token):
    raise HubRejected("schema", f"non-finite number {token}")


@dataclass
class Envelope:
    instance_id: str
    count: int
    bundle_sha256: str


def load(data: bytes) -> tuple[dict, dict]:
    """(envelope, bundle) after the envelope checks: shape, count and hash. A mismatch is `rejected:envelope`."""
    try:
        obj = json.loads(data, parse_float=_no_float, parse_constant=_no_const)
    except HubRejected as e:
        raise HubRejected("envelope", e.args[0].split(": ", 1)[1]) from None
    except (ValueError, UnicodeDecodeError, RecursionError) as e:
        raise HubRejected("envelope", f"not JSON: {e.__class__.__name__}") from None
    if not isinstance(obj, dict) or set(obj) != {"envelope", "bundle"}:
        raise HubRejected("envelope", "the file must be exactly {envelope, bundle}")
    env, b = obj["envelope"], obj["bundle"]
    if not isinstance(env, dict) or set(env) != ENVELOPE_KEYS:
        raise HubRejected("envelope", f"envelope keys must be exactly {sorted(ENVELOPE_KEYS)}")
    if not isinstance(env["instance_id"], str) or not ID_RE.fullmatch(env["instance_id"]):
        raise HubRejected("envelope", "bad instance_id")
    if not _is_int(env["count"]) or not isinstance(env["bundle_sha256"], str) or not SHA_RE.fullmatch(env["bundle_sha256"]):
        raise HubRejected("envelope", "bad count or bundle_sha256")
    if not isinstance(b, dict):
        raise HubRejected("envelope", "bundle must be an object")
    try:
        digest = sha256_obj(b)
    except (ValueError, RecursionError) as e:       # e.g. a lone surrogate cannot be UTF-8 encoded: never an exception that stops the run
        raise HubRejected("envelope", f"bundle cannot be hashed: {e.__class__.__name__}") from None
    if digest != env["bundle_sha256"]:
        raise HubRejected("envelope", "bundle_sha256 does not match the bundle (tampered or re-serialised)")
    n = 1 + len(b.get("drafts") or []) + len(b.get("verdicts") or []) + (1 if b.get("thesis") else 0) \
        if isinstance(b.get("drafts"), list) and isinstance(b.get("verdicts"), list) else -1
    if n != env["count"]:
        raise HubRejected("envelope", f"count {env['count']} does not match the {n} rows in the bundle")
    return env, b


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _bad(msg: str):
    raise HubRejected("schema", msg)


def _walk_forbidden(o, path="bundle"):
    if isinstance(o, dict):
        for k, v in o.items():
            if k in FORBIDDEN_ANYWHERE:
                _bad(f"key {k!r} is never accepted ({path}): no submitter, token or evidence quote may reach the Hub")
            _walk_forbidden(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            _walk_forbidden(v, f"{path}[{i}]")


def _closed(o, keys: set, what: str, required: set | None = None):
    if not isinstance(o, dict):
        _bad(f"{what} must be an object")
    extra, missing = set(o) - keys, (required if required is not None else keys) - set(o)
    if extra or missing:
        _bad(f"{what}: unknown keys {sorted(extra)}, missing keys {sorted(missing)}")


# D85: exactly one DAY/SHORT entry with windows [1,2,3], exactly one
# SWING entry with [5,10,15], unique classes, exactly one deciding
# grade overall. Type-check window_sessions BEFORE sorting (a bare int
# would raise TypeError, not a clean rejection).
HGRADE_WINDOWS = {"DAY/SHORT": [1, 2, 3], "SWING": [5, 10, 15]}


def _validate_horizon_grades(value, what):
    if not isinstance(value, list) or not value:
        _bad(f"{what} must be a non-empty list")
    seen = set()
    for i, g in enumerate(value):
        _closed(g, {"horizon", "window_sessions", "decides"}, f"{what}[{i}]")
        h = g["horizon"]
        if h not in HGRADE_WINDOWS:
            _bad(f"{what}[{i}].horizon must be DAY/SHORT or SWING")
        if h in seen:
            _bad(f"{what}[{i}].horizon {h} duplicated (one entry per class)")
        seen.add(h)
        ws = g["window_sessions"]
        if (not isinstance(ws, list) or not ws
                or not all(isinstance(x, int) and not isinstance(x, bool)
                           and x >= 1 for x in ws)):
            _bad(f"{what}[{i}].window_sessions must be a list of positive ints")
        if sorted(ws) != sorted(HGRADE_WINDOWS[h]):
            _bad(f"{what}[{i}].window_sessions must be "
                 f"{HGRADE_WINDOWS[h]} for {h}")
        if not isinstance(g["decides"], bool):
            _bad(f"{what}[{i}].decides must be a boolean")
    for h in HGRADE_WINDOWS:
        if h not in seen:
            _bad(f"{what} missing required class {h}")
    if sum(1 for g in value if g["decides"]) != 1:
        _bad(f"{what}: exactly one entry must have decides=true (D85)")


def _id(v, what):
    if not isinstance(v, str) or not ID_RE.fullmatch(v):
        _bad(f"{what} must be an id (letters, digits, _ . : -)")
    return v


def _text(v, what):
    if not isinstance(v, str) or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", v):
        _bad(f"{what} must be text without control characters")
    return v


def _texts(v, what):
    if not isinstance(v, list):
        _bad(f"{what} must be a list of text")
    for i, x in enumerate(v):
        _text(x, f"{what}[{i}]")


def dec(v, what) -> Decimal:
    if not isinstance(v, str) or not DEC_RE.fullmatch(v):
        _bad(f"{what} must be a decimal string")
    return Decimal(v)


def _date(v, what) -> date:
    if not isinstance(v, str) or not DATE_RE.fullmatch(v):
        _bad(f"{what} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(v)
    except ValueError:
        _bad(f"{what} is not a date")


def _at(v, what) -> datetime:
    if not isinstance(v, str) or not AT_RE.fullmatch(v):
        _bad(f"{what} must be YYYY-MM-DDTHH:MM:SSZ")
    try:
        return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        _bad(f"{what} is not a time")


def _evidence_body(ev, what):
    if not isinstance(ev, list):
        _bad(f"{what} must be a list")
    for i, e in enumerate(ev):
        _closed(e, {"ref", "note"}, f"{what}[{i}]", {"ref"})
        _ref(e["ref"], f"{what}[{i}].ref")
        if "note" in e:
            _text(e["note"], f"{what}[{i}].note")


def _ref(v, what):
    if not isinstance(v, str) or not re.fullmatch(r"https?://[^\s\x00-\x1f\x7f]{1,500}", v):
        _bad(f"{what} must be a URL")


def _check_plan(plan, symbol: str, plan_date: date, what: str):
    _closed(plan, PLAN_KEYS, what, PLAN_REQUIRED)
    if plan["ticker"] != symbol:
        _bad(f"{what}.ticker {plan['ticker']!r} is not the idea's symbol")
    entry, stop, target = dec(plan["entry_price"], "entry_price"), dec(plan["stop_price"], "stop_price"), dec(plan["target_price"], "target_price")
    z = plan["entry_zone"]
    _closed(z, {"low", "high"}, f"{what}.entry_zone")
    lo, hi = dec(z["low"], "entry_zone.low"), dec(z["high"], "entry_zone.high")
    if not (0 < stop < lo <= entry <= hi < target):
        _bad("price order: stop < entry_zone.low <= entry_price <= entry_zone.high < target must hold")
    valid, tstop = _date(plan["entry_valid_until"], "entry_valid_until"), _date(plan["time_stop_date"], "time_stop_date")
    if not (plan_date <= valid <= tstop):
        _bad("dates: plan_date <= entry_valid_until <= time_stop_date must hold")
    for k in PLAN_TEXT & set(plan):
        _text(plan[k], f"{what}.{k}")
    for k in PLAN_LISTS & set(plan):
        _texts(plan[k], f"{what}.{k}")
    if "earnings_window" in plan and plan["earnings_window"] not in EARNINGS:
        _bad("earnings_window must be NONE, CONTAINED or UNKNOWN")
    return entry, stop, target


def recompute_derived(entry: Decimal, stop: Decimal, target: Decimal) -> dict:
    q = lambda x: format(x.quantize(Q6, rounding=ROUND_HALF_EVEN), "f")  # noqa: E731
    return {"expected_profit_pct": q(CTX.divide(CTX.multiply(target - entry, Decimal(100)), entry)),
            "max_risk_pct": q(CTX.divide(CTX.multiply(entry - stop, Decimal(100)), entry)),
            "risk_reward": q(CTX.divide(target - entry, entry - stop))}


@dataclass
class Parsed:
    envelope: dict
    bundle: dict
    idea: dict
    plan_date: date
    bars_as_of: datetime
    approved: bool
    thesis_evidence: list | None      # references only


def validate(env: dict, b: dict) -> Parsed:
    """The closed-schema re-validation; raises HubRejected(code, message). A hostile shape that trips a Python error is a rejection
    too: one bad file must never stop the ingest run (it would stay un-receipted and block every later file)."""
    try:
        return _validate(env, b)
    except HubRejected:
        raise
    except (TypeError, KeyError, AttributeError, ValueError, IndexError, RecursionError, ArithmeticError) as e:
        raise HubRejected("schema", f"malformed bundle ({e.__class__.__name__})") from None


def _validate(env: dict, b: dict) -> Parsed:
    _closed(b, BUNDLE_KEYS, "bundle")
    if b["schema"] != FORMAT:
        _bad(f"schema must be {FORMAT!r}")
    _walk_forbidden(b)
    idea = b["idea"]
    _closed(idea, IDEA_KEYS, "idea")
    _id(idea["idea_id"], "idea_id")
    if idea["origin"] not in ORIGINS or idea["visibility"] not in VISIBILITIES:
        _bad("idea.origin must be system|user and idea.visibility public|submitter")
    for k in ("symbol", "benchmark"):
        if not isinstance(idea[k], str) or not SYMBOL_RE.fullmatch(idea[k]):
            _bad(f"idea.{k} must be a ticker symbol")
    plan_date, bars_as_of = _date(idea["plan_date"], "plan_date"), _at(idea["bars_as_of"], "bars_as_of")
    drafts, verdicts = b["drafts"], b["verdicts"]
    if not isinstance(drafts, list) or not drafts or not isinstance(verdicts, list):
        _bad("drafts must be a non-empty list and verdicts a list")
    by_id: dict[str, dict] = {}
    for i, d in enumerate(drafts):
        _closed(d, DRAFT_KEYS, f"drafts[{i}]")
        _id(d["draft_id"], "draft_id")
        if d["draft_id"] in by_id or d["n"] != i + 1:
            _bad("draft ids must be unique and n must run 1, 2, ... in order")
        by_id[d["draft_id"]] = d
        body = d["body"]
        _closed(body, BODY_KEYS, f"drafts[{i}].body", {"decision", "reasons"})
        _walk_model_text(body)
        if body["decision"] not in ("DISCARD", "PROPOSE"):
            _bad("body.decision must be DISCARD or PROPOSE")
        _texts(body["reasons"], "body.reasons")
        for k in ("catalysts", "risks"):
            if k in body:
                _texts(body[k], f"body.{k}")
        if "evidence" in body:
            _evidence_body(body["evidence"], "body.evidence")
        if body["decision"] == "PROPOSE":
            if "plan" not in body:
                _bad("a PROPOSE draft needs a plan")
            _check_plan(body["plan"], idea["symbol"], plan_date, "body.plan")
        elif "plan" in body:
            _bad("a DISCARD draft has no plan")
        v = d["validator"]
        _closed(v, VALIDATOR_KEYS, f"drafts[{i}].validator")
        if not isinstance(v["valid"], bool):
            _bad("validator.valid must be a boolean")
        _text(v["profile_hash"], "validator.profile_hash")
        if not isinstance(v["rules"], list):
            _bad("validator.rules must be a list")
        for r in v["rules"]:
            _closed(r, {"rule", "passed", "detail"}, "validator rule")
            if not isinstance(r["passed"], bool):
                _bad("validator rule.passed must be a boolean")
            _text(r["rule"], "rule.rule"); _text(r["detail"], "rule.detail")
        if v["derived"] is not None:
            _closed(v["derived"], DERIVED_KEYS, "validator.derived",
                    required=DERIVED_KEYS - {"horizon_grades"})
            if "horizon_grades" in v["derived"]:
                _validate_horizon_grades(v["derived"]["horizon_grades"],
                                         "validator.derived.horizon_grades")
        if _at(v["bars_as_of"], "validator.bars_as_of") != bars_as_of:
            _bad("validator.bars_as_of differs from the idea's bars_as_of")
    seen = set()
    last_round: dict[str, tuple[int, str]] = {}
    for i, vd in enumerate(verdicts):
        _closed(vd, VERDICT_KEYS, f"verdicts[{i}]")
        _id(vd["verdict_id"], "verdict_id")
        if vd["draft_id"] not in by_id:
            _bad(f"verdict {vd['verdict_id']} names a draft that is not in the bundle")
        if not _is_int(vd["round"]) or vd["round"] < 1 or vd["verdict"] not in VERDICTS or (vd["draft_id"], vd["round"]) in seen:
            _bad("verdict: round >= 1 and unique per draft, verdict approve|require_changes|reject")
        seen.add((vd["draft_id"], vd["round"]))
        if not isinstance(vd["concerns"], list):
            _bad("concerns must be a list")
        for c in vd["concerns"]:
            _closed(c, {"severity", "text"}, "concern")
            _text(c["severity"], "concern.severity"); _text(c["text"], "concern.text")
        if vd["draft_id"] not in last_round or vd["round"] > last_round[vd["draft_id"]][0]:
            last_round[vd["draft_id"]] = (vd["round"], vd["verdict"])
    ids = [x["verdict_id"] for x in verdicts]
    if len(ids) != len(set(ids)):
        _bad("verdict ids must be unique")

    t = b["thesis"]
    approved, evidence = False, None
    if t is not None:
        _closed(t, THESIS_KEYS, "thesis")
        _id(t["thesis_id"], "thesis_id")
        if t["version"] != 1 or not _is_int(t["version"]):
            _bad("thesis.version must be 1 (a revision is a draft, not a thesis version)")
        d = by_id.get(t["draft_id"])
        if d is None or d["body"]["decision"] != "PROPOSE" or d["validator"]["valid"] is not True:
            _bad("thesis.draft_id must name a PROPOSE draft the validator passed")
        if t["plan"] != d["body"]["plan"]:
            _bad("thesis.plan differs from the plan of its draft")
        entry, stop, target = _check_plan(t["plan"], idea["symbol"], plan_date, "thesis.plan")
        _closed(t["derived"], DERIVED_KEYS, "thesis.derived",
                required=DERIVED_KEYS - {"horizon_grades"})
        if "horizon_grades" in t["derived"]:
            _validate_horizon_grades(t["derived"]["horizon_grades"],
                                     "thesis.derived.horizon_grades")
        want = recompute_derived(entry, stop, target)
        for k, v in want.items():
            if t["derived"][k] != v:
                raise HubRejected("derived", f"{k} supplied {t['derived'][k]!r}, recomputed {v}")
        if not _is_int(t["derived"]["horizon_sessions"]) or t["derived"]["horizon_sessions"] < 1:
            raise HubRejected("derived", "horizon_sessions must be a positive integer")
        snap = t["snapshot"]
        _closed(snap, {"reference_price", "bars_as_of"}, "thesis.snapshot")
        if dec(t["derived"]["reference_price"], "derived.reference_price") != dec(snap["reference_price"], "snapshot.reference_price"):
            raise HubRejected("derived", "reference_price differs from the snapshot's")
        if _at(snap["bars_as_of"], "snapshot.bars_as_of") != bars_as_of:
            _bad("snapshot.bars_as_of differs from the idea's bars_as_of")
        if d["validator"]["derived"] is not None and d["validator"]["derived"] != t["derived"]:
            raise HubRejected("derived", "the validator report's derived numbers differ from the thesis's")
        _evidence_body(t["evidence"], "thesis.evidence")
        evidence = [{"ref": e["ref"]} for e in t["evidence"]]
        if not isinstance(t["approved"], bool):
            _bad("thesis.approved must be a boolean")
        approved = last_round.get(t["draft_id"], (0, ""))[1] == "approve"
        if t["approved"] != approved:
            raise HubRejected("approval", f"approved={t['approved']} but the latest verdict of the draft says {last_round.get(t['draft_id'], (0, 'none'))[1]}")
    if idea["origin"] == "system" and idea["visibility"] != "public":
        raise HubRejected("visibility", "a system idea is public")
    if idea["origin"] == "user" and (idea["visibility"] == "public") != approved:
        raise HubRejected("visibility", "a user idea is public only with an approved thesis, and submitter otherwise")
    return Parsed(env, b, idea, plan_date, bars_as_of, approved, evidence)


def _walk_model_text(body):
    """A model may not supply a derived field or bars_as_of, anywhere in its draft."""
    if isinstance(body, dict):
        for k, v in body.items():
            if k in MODEL_FORBIDDEN:
                raise HubRejected("derived", f"the draft carries {k!r}, which only code may compute")
            _walk_model_text(v)
    elif isinstance(body, list):
        for v in body:
            _walk_model_text(v)
