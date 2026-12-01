"""The Analysts outbox bundle (`analysts filing pending`, envelope `analysts-outbox/1`), parsed and verified without any
database: docs/registrar.md section 3a. Any failure raises BundleRefused and the caller writes nothing.

Only bytes are read here. The bundle file is the single thing the Registrar takes from the Analysts side."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

FORMAT = "analysts-outbox/1"
INSTANCE_RE = re.compile(r"^an-[0-9a-f]{32}\Z")
HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
AT_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
SUBJECT_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}\Z")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

ENVELOPE_KEYS = {"format", "instance_id", "generated_at", "count", "first_id", "last_id", "bundle_sha256"}
TOP_KEYS = {"envelope", "pending"}
ROW_KEYS = {"id", "thesis_id", "kind", "payload", "at"}
KINDS = ("frozen_thesis", "counsel_verdict", "lifecycle")
PAYLOAD_KEYS = {
    "frozen_thesis": {"thesis_id", "version", "content_hash", "origin", "content", "shadow_track", "frozen_at"},
    "counsel_verdict": {"version", "content_hash", "verdict", "concerns", "reasoning", "model", "vendor", "at"},
    "lifecycle": {"to_state", "from_state", "version", "content_hash", "actor_role", "note", "at"},
}
# Keys a payload MAY carry besides its required set. `analyst_identity` (R-99) is the Analyst's stamp: outside `content`, so outside
# content_hash; bundles from before it simply lack it (the version is then "unknown", never backfilled).
OPTIONAL_PAYLOAD_KEYS = {"frozen_thesis": {"analyst_identity"}}
IDENTITY_SOURCE = "person_declaration"
IDENTITY_STATUSES = ("declared", "partial", "undeclared")
IDENTITY_KEYS = {"status", "vendor", "model", "prompt_version", "prompt_sha256", "prompt_files", "source"}
VERDICTS = ("approve", "require_changes", "reject")
ROLES = ("analyst", "counsel", "operator")
STATES = ("submitted_to_counsel", "disputed", "shelved", "withdrawn", "approved_by_counsel", "presented_to_user",
          "user_accepted", "user_declined", "expired")
FROM_STATES = STATES + ("draft", "revising")
# who the idea came from, one per lineage; the one list the whole Registrar validates against (the database CHECK: migration 0026)
ORIGINS = ("analyst", "user", "earnings_filter")
INSTRUMENTS = ("stock", "etf")
DIRECTIONS = ("long", "short")
SOURCES = ("datafeeder", "newsfeeder", "eventhub")
METRICS = ("return", "excess_return")
CONFIDENCE = ("low", "medium", "high")
EDGE = ("supported", "weak", "no_edge")
COND_TYPES = ("price_above", "price_below", "close_above", "close_below", "pct_move_up", "pct_move_down")
PLAN_KEYS = {"entry", "exit", "stop", "target", "entry_window_sessions", "max_holding_days"}
# the closed key sets of a frozen content and of an evidence item (Analysts thesis.FIELDS): an unknown key is outside text
# that would be stored in content_json and filings.payload without any check, so it is refused
CONTENT_KEYS = {"subject", "instrument", "direction", "claim", "horizon_sessions", "benchmark", "success", "invalidation", "as_of",
                "evidence", "risks", "confidence", "rationale", "data_quality", "sample", "memory_claims", "trigger", "lens", "plan",
                "origin", "edge_assessment", "interpretation", "assumptions", "recommendation", "earnings"}
# idea-intake fields (Analysts Phase 1; required there for user theses, optional here: the Registrar is strict about shape only)
MAX_INTERPRETATION, MAX_ASSUMPTIONS, MAX_ASSUMPTION = 500, 10, 300
# optional `recommendation` {action, reason, wait_for iff wait} and `earnings` {next_report_date, inside_window, source}
# (Analysts, 2026-11-21): the Analyst's labelled text and a feeder fact, stored in the content copy only, never scored
ACTIONS = ("enter", "wait", "avoid")
MAX_REASON = 300
EARNINGS_KEYS = {"next_report_date", "inside_window", "source"}
EARNINGS_SOURCES = ("datafeeder", "unknown")
DATE_RE = re.compile(r"^\d{4}-\d\d-\d\d\Z", re.ASCII)
EVIDENCE_KEYS = {"source", "ref", "known_at", "what", "quote", "time_estimated"}
LEVEL_TYPES = ("price_above", "price_below", "close_above", "close_below")
PCT_TYPES = ("pct_move_up", "pct_move_down")
DOWN_TYPES = ("price_below", "close_below", "pct_move_down")
UP_TYPES = ("price_above", "close_above", "pct_move_up")


class BundleRefused(Exception):
    """The whole bundle is refused: nothing is written. `row_id` is the offending outbox id when one row caused it."""

    def __init__(self, reason: str, row_id: int | None = None):
        self.reason, self.row_id = reason, row_id
        super().__init__(f"row {row_id}: {reason}" if row_id is not None else reason)


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse_time(value, what: str, row_id=None) -> datetime:
    if not isinstance(value, str):
        raise BundleRefused(f"{what} must be a UTC time string", row_id)
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise BundleRefused(f"{what} is not a valid time: {value!r}", row_id) from None
    if t.tzinfo is None:
        raise BundleRefused(f"{what} has no timezone: {value!r}", row_id)
    return t.astimezone(timezone.utc)


@dataclass(frozen=True)
class Row:
    id: int
    thesis_id: int
    kind: str
    payload: dict
    at: datetime
    row_hash: str


@dataclass(frozen=True)
class Bundle:
    instance_id: str
    rows: list
    bundle_sha256: str
    generated_at: str
    data: bytes


def _nonfinite(token):
    raise BundleRefused(f"non-finite number {token} in the bundle")


def _finite_float(text):
    v = float(text)
    if v != v or v in (float("inf"), float("-inf")):
        raise BundleRefused(f"non-finite number {text} in the bundle")
    return v


def parse(data: bytes) -> Bundle:
    try:
        obj = json.loads(data, parse_constant=_nonfinite, parse_float=_finite_float)
    except (ValueError, UnicodeDecodeError):
        raise BundleRefused("bundle is not valid json") from None
    if not isinstance(obj, dict):
        raise BundleRefused("bundle must be a JSON object with envelope and pending")
    if extra := set(obj) - TOP_KEYS:
        raise BundleRefused(f"unknown top-level key(s): {sorted(extra)}")
    for k in sorted(TOP_KEYS):
        if k not in obj:
            raise BundleRefused(f"bundle has no {k}")
    env, pending = obj["envelope"], obj["pending"]
    if not isinstance(env, dict):
        raise BundleRefused("envelope must be an object")
    if extra := set(env) - ENVELOPE_KEYS:
        raise BundleRefused(f"unknown envelope key(s): {sorted(extra)}")
    for k in sorted(ENVELOPE_KEYS):
        if k not in env:
            raise BundleRefused(f"envelope missing {k}")
    if env["format"] != FORMAT:
        raise BundleRefused(f"envelope format {env['format']!r} is not {FORMAT!r} (a newer or unknown version): refused")
    if not isinstance(env["instance_id"], str) or not INSTANCE_RE.match(env["instance_id"]):
        raise BundleRefused(f"envelope instance_id is malformed: {env['instance_id']!r}")
    if not isinstance(pending, list):
        raise BundleRefused("pending must be a list")
    if not _is_int(env["count"]) or env["count"] != len(pending):
        raise BundleRefused(f"envelope count {env['count']!r} differs from the {len(pending)} rows")
    ids = [r.get("id") if isinstance(r, dict) else None for r in pending]
    if pending and not all(_is_int(i) for i in ids):
        raise BundleRefused("every row needs an integer id")
    want_first, want_last = (min(ids), max(ids)) if pending else (None, None)
    if env["first_id"] != want_first:
        raise BundleRefused(f"envelope first_id {env['first_id']!r} is not the smallest row id {want_first!r}")
    if env["last_id"] != want_last:
        raise BundleRefused(f"envelope last_id {env['last_id']!r} is not the largest row id {want_last!r}")
    if sha256(pending) != env["bundle_sha256"]:
        raise BundleRefused("envelope bundle_sha256 differs from the hash of the rows: the bundle was altered")
    if ids != sorted(set(ids)):
        raise BundleRefused("row ids must be strictly increasing")
    rows = [_parse_row(r) for r in pending]
    return Bundle(env["instance_id"], rows, env["bundle_sha256"], str(env["generated_at"]), data)


def _parse_row(r) -> Row:
    if not isinstance(r, dict):
        raise BundleRefused("a row must be an object")
    rid = r.get("id")
    if extra := set(r) - ROW_KEYS:
        raise BundleRefused(f"unknown key(s) in row: {sorted(extra)}", rid)
    if missing := ROW_KEYS - set(r):
        raise BundleRefused(f"row missing {sorted(missing)}", rid)
    if not _is_int(rid) or rid < 1:
        raise BundleRefused(f"id must be a positive integer: {rid!r}", rid if _is_int(rid) else None)
    if not _is_int(r["thesis_id"]) or r["thesis_id"] < 1:
        raise BundleRefused("thesis_id must be a positive integer", rid)
    if r["kind"] not in KINDS:
        raise BundleRefused(f"kind {r['kind']!r} is not one of {', '.join(KINDS)}", rid)
    if not isinstance(r["at"], str) or not AT_RE.match(r["at"]):
        raise BundleRefused(f"at must be UTC YYYY-MM-DDTHH:MM:SSZ: {r['at']!r}", rid)
    p = r["payload"]
    if not isinstance(p, dict):
        raise BundleRefused("payload must be an object", rid)
    need = PAYLOAD_KEYS[r["kind"]]
    if not need <= set(p) <= need | OPTIONAL_PAYLOAD_KEYS.get(r["kind"], set()):
        raise BundleRefused(f"payload keys of a {r['kind']} must be exactly {sorted(need)}"
                            + (f" (plus optionally {sorted(OPTIONAL_PAYLOAD_KEYS[r['kind']])})" if r["kind"] in OPTIONAL_PAYLOAD_KEYS else ""), rid)
    if r["kind"] == "frozen_thesis" and p["thesis_id"] != r["thesis_id"]:
        raise BundleRefused(f"payload thesis_id {p['thesis_id']!r} differs from the row's {r['thesis_id']!r}", rid)
    if not _is_int(p["version"]) or p["version"] < 1:
        raise BundleRefused("payload version must be an integer from 1", rid)
    if not isinstance(p["content_hash"], str) or not HEX64.match(p["content_hash"]):
        raise BundleRefused("payload content_hash must be 64 lower-case hex characters", rid)
    return Row(rid, r["thesis_id"], r["kind"], p, parse_time(r["at"], "at", rid), sha256(r))


# ------------------------------------------------------------------------------------------------ per-kind checks
def _text(v, what, rid, *, cap=None, required=True):
    if v is None and not required:
        return None
    if not isinstance(v, str) or (required and not v.strip()) or CONTROL_RE.search(v) or (cap and len(v) > cap):
        raise BundleRefused(f"{what} must be text" + (f" of at most {cap} characters" if cap else ""), rid)
    return v


def strip_quotes(content: dict) -> dict:
    """A copy of the content without evidence `quote` fields (outside text never reaches the database)."""
    out = json.loads(json.dumps(content))
    for e in out.get("evidence", []):
        if isinstance(e, dict):
            e.pop("quote", None)
    return out


def _ident_text(v, what, rid, cap):
    """Identity text: NFC-normalised; control characters, format characters (Cf) and line/paragraph separators are refused."""
    if v is None:
        return None
    if not isinstance(v, str) or not v.strip():
        raise BundleRefused(f"{what} must be non-empty text or null", rid)
    v = unicodedata.normalize("NFC", v)
    if len(v) > cap or any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in v):
        raise BundleRefused(f"{what} must be plain text of at most {cap} characters (no control, format or line-separator characters)", rid)
    return v


def check_identity(ident, rid=None):
    """The optional Analyst stamp: exactly the closed key set, the status rule (declared = vendor and model, partial = at least one of
    vendor, model, prompt_version, undeclared = none: nothing is invented), a pinned source and a consistent prompt hash.
    Returns a normalised copy."""
    if not isinstance(ident, dict) or set(ident) != IDENTITY_KEYS:
        raise BundleRefused(f"analyst_identity must be an object with exactly the keys {sorted(IDENTITY_KEYS)}", rid)
    if ident["status"] not in IDENTITY_STATUSES:
        raise BundleRefused(f"analyst_identity.status must be one of {', '.join(IDENTITY_STATUSES)}", rid)
    out = dict(ident)
    for k, cap in (("vendor", 40), ("model", 80), ("prompt_version", 80)):
        out[k] = _ident_text(ident[k], f"analyst_identity.{k}", rid, cap)
    given = [out[k] is not None for k in ("vendor", "model", "prompt_version")]
    st = ident["status"]
    if st == "undeclared" and any(given):
        raise BundleRefused("analyst_identity is undeclared but carries a vendor, model or prompt_version", rid)
    if st == "declared" and not (out["vendor"] and out["model"]):
        raise BundleRefused("analyst_identity is declared but lacks a vendor or a model", rid)
    if st == "partial" and not any(given):
        raise BundleRefused("analyst_identity is partial but carries no vendor, model or prompt_version", rid)
    sha = ident["prompt_sha256"]
    if sha is not None and (not isinstance(sha, str) or not HEX64.match(sha)):
        raise BundleRefused("analyst_identity.prompt_sha256 must be 64 lower-case hex characters or null", rid)
    files = ident["prompt_files"]
    if not isinstance(files, list) or len(files) > 20 or any(not isinstance(x, str) or not x or len(x) > 100 or CONTROL_RE.search(x) for x in files):
        raise BundleRefused("analyst_identity.prompt_files must be a short list of file names", rid)
    if (sha is None) != (not files):
        raise BundleRefused("analyst_identity.prompt_sha256 and prompt_files go together: both set or both empty", rid)
    if ident["source"] != IDENTITY_SOURCE:
        raise BundleRefused(f"analyst_identity.source must be {IDENTITY_SOURCE!r}", rid)
    return out


def check_frozen(row: Row) -> dict:
    """Verify and normalise a frozen_thesis row. Returns the fields to store (content already quote-free)."""
    p, rid = row.payload, row.id
    content = p["content"]
    if not isinstance(content, dict):
        raise BundleRefused("content must be an object", rid)
    if extra := set(content) - CONTENT_KEYS:
        raise BundleRefused(f"content has unknown key(s) {sorted(extra)} (the frozen content key set is closed)", rid)
    if sha256(content) != p["content_hash"]:
        raise BundleRefused("content_hash does not match the sha256 of the content: the thesis was altered", rid)
    if "interpretation" in content:
        _text(content["interpretation"], "interpretation", rid, cap=MAX_INTERPRETATION)
    if "assumptions" in content:
        a = content["assumptions"]
        if not isinstance(a, list) or not 1 <= len(a) <= MAX_ASSUMPTIONS:
            raise BundleRefused(f"assumptions must be a list of 1 to {MAX_ASSUMPTIONS} texts", rid)
        for i, x in enumerate(a):
            _text(x, f"assumptions[{i}]", rid, cap=MAX_ASSUMPTION)
    if "recommendation" in content:
        check_recommendation(content["recommendation"], rid)
    if "earnings" in content:
        check_earnings(content["earnings"], rid)
    if p["origin"] not in ORIGINS:
        raise BundleRefused(f"origin must be one of {', '.join(ORIGINS)}", rid)
    if content.get("origin") != p["origin"]:
        raise BundleRefused(f"origin {p['origin']!r} differs from content.origin {content.get('origin')!r}", rid)
    if not isinstance(p["shadow_track"], bool):
        raise BundleRefused("shadow_track must be a boolean", rid)
    ident = check_identity(p["analyst_identity"], rid) if "analyst_identity" in p else None
    frozen_at = parse_time(p["frozen_at"], "frozen_at", rid)
    trig = content.get("trigger")
    if trig is not None:
        if not isinstance(trig, dict) or not isinstance(trig.get("kind"), str):
            raise BundleRefused("trigger must be {kind, ref}", rid)
        if trig["kind"].strip().lower() == "analysis_request":
            raise BundleRefused("trigger.kind analysis_request is refused: analysis requests are reports, never theses", rid)
    subject = content.get("subject")
    if not isinstance(subject, str) or not SUBJECT_RE.match(subject):
        raise BundleRefused(f"subject must be an upper-case ticker: {subject!r}", rid)
    if content.get("instrument") not in INSTRUMENTS:
        raise BundleRefused("instrument must be stock or etf", rid)
    if content.get("direction") not in DIRECTIONS:
        raise BundleRefused(f"direction must be long or short: {content.get('direction')!r}", rid)
    h = content.get("horizon_sessions")
    if not _is_int(h) or not 1 <= h <= 60:
        raise BundleRefused("horizon_sessions must be an integer from 1 to 60", rid)
    bench = _text(content.get("benchmark"), "benchmark", rid, cap=20)
    succ = content.get("success")
    if (not isinstance(succ, dict) or set(succ) != {"metric", "threshold_pct", "window_sessions"} or succ["metric"] not in METRICS
            or not _is_num(succ["threshold_pct"]) or succ["threshold_pct"] <= 0
            or not _is_int(succ["window_sessions"]) or not 1 <= succ["window_sessions"] <= h):
        raise BundleRefused("success must be {metric: return|excess_return, threshold_pct > 0, window_sessions <= horizon_sessions}", rid)
    _check_plan(content.get("plan"), rid, content.get("direction"), succ["metric"])
    as_of = parse_time(content.get("as_of"), "as_of", rid)
    if as_of > frozen_at:
        raise BundleRefused(f"as_of {content['as_of']} is after frozen_at {p['frozen_at']} (look-ahead)", rid)
    ev = content.get("evidence")
    if not isinstance(ev, list) or not ev:
        raise BundleRefused("a thesis needs at least one evidence item", rid)
    evidence = []
    for i, e in enumerate(ev):
        if not isinstance(e, dict) or e.get("source") not in SOURCES:
            raise BundleRefused(f"evidence[{i}].source must be one of {', '.join(SOURCES)}", rid)
        if extra := set(e) - EVIDENCE_KEYS:
            raise BundleRefused(f"evidence[{i}] has unknown key(s) {sorted(extra)}: only ids, references and times are stored", rid)
        ref = _text(e.get("ref"), f"evidence[{i}].ref", rid, cap=300)
        known = parse_time(e.get("known_at"), f"evidence[{i}].known_at", rid)
        if known > as_of:
            raise BundleRefused(f"evidence[{i}].known_at {e['known_at']} is after as_of (look-ahead)", rid)
        te = e.get("time_estimated", False)
        if not isinstance(te, bool):
            raise BundleRefused(f"evidence[{i}].time_estimated must be a boolean", rid)
        evidence.append({"source": e["source"], "ref": ref, "known_at": known, "time_estimated": te,
                         "what": _text(e.get("what"), f"evidence[{i}].what", rid, required=False)})
    for key, allowed in (("confidence", CONFIDENCE), ("edge_assessment", EDGE)):
        if content.get(key) is not None and content[key] not in allowed:
            raise BundleRefused(f"{key} must be one of {', '.join(allowed)}", rid)
    for key, keys in (("trigger", {"kind", "ref"}), ("lens", {"name", "version"})):
        if content.get(key) is not None and (not isinstance(content[key], dict) or not set(content[key]) <= keys):
            raise BundleRefused(f"{key} must be an object with keys {sorted(keys)}", rid)
    lens_c = content.get("lens")
    if lens_c is not None and ((("name" in lens_c) and not isinstance(lens_c["name"], str))
                               or (("version" in lens_c) and (isinstance(lens_c["version"], bool) or not isinstance(lens_c["version"], (str, int, float))))):
        raise BundleRefused("lens.name must be text and lens.version a text or a number", rid)
    dq = content.get("data_quality", [])
    if not isinstance(dq, list) or any(not isinstance(x, str) for x in dq):
        raise BundleRefused("data_quality must be a list of flags", rid)
    clean = strip_quotes(content)
    lens, trig = content.get("lens") or {}, content.get("trigger") or {}
    return {
        "version": p["version"], "content_hash": p["content_hash"], "origin": p["origin"], "frozen_at": frozen_at, "as_of": as_of,
        "shadow_track": p["shadow_track"], "subject": subject, "instrument": content["instrument"], "direction": content["direction"],
        "benchmark": bench, "horizon_sessions": h, "success": succ, "plan": content["plan"], "confidence": content.get("confidence"),
        "edge_assessment": content.get("edge_assessment"), "trigger_kind": trig.get("kind"),
        "trigger_ref": trig.get("ref") if isinstance(trig.get("ref"), str) else None,
        "lens_name": lens.get("name"), "lens_version": str(lens["version"]) if "version" in lens else None,
        "data_quality": dq, "claim": content.get("claim") if isinstance(content.get("claim"), str) else None,
        "invalidation": content.get("invalidation") if isinstance(content.get("invalidation"), str) else None,
        "rationale": content.get("rationale") if isinstance(content.get("rationale"), str) else None,
        "risks": content.get("risks"), "content": clean, "evidence": evidence, "analyst_identity": ident,
    }


def check_recommendation(rec, rid=None) -> dict:
    """`{action: enter|wait|avoid, reason: text <= 300, wait_for: text <= 300}`; `wait_for` is required when the action is
    `wait` and refused otherwise; no other key."""
    if not isinstance(rec, dict):
        raise BundleRefused("recommendation must be an object {action, reason[, wait_for]}", rid)
    keys = {"action", "reason", "wait_for"} if rec.get("action") == "wait" else {"action", "reason"}
    if set(rec) != keys:
        raise BundleRefused(f"recommendation keys must be exactly {sorted(keys)} (wait_for only with action wait)", rid)
    if rec["action"] not in ACTIONS:
        raise BundleRefused(f"recommendation.action must be one of {', '.join(ACTIONS)}", rid)
    _text(rec["reason"], "recommendation.reason", rid, cap=MAX_REASON)
    if "wait_for" in rec:
        _text(rec["wait_for"], "recommendation.wait_for", rid, cap=MAX_REASON)
    return rec


def check_earnings(e, rid=None) -> dict:
    """`{next_report_date: YYYY-MM-DD | null, inside_window: bool | null, source: datafeeder|unknown}`, exactly these keys;
    `inside_window` must be null when the date is null."""
    if not isinstance(e, dict) or set(e) != EARNINGS_KEYS:
        raise BundleRefused(f"earnings must be an object with exactly the keys {sorted(EARNINGS_KEYS)}", rid)
    d = e["next_report_date"]
    if d is not None:
        if not isinstance(d, str) or not DATE_RE.match(d):
            raise BundleRefused(f"earnings.next_report_date must be YYYY-MM-DD or null: {d!r}", rid)
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            raise BundleRefused(f"earnings.next_report_date is not a calendar date: {d!r}", rid) from None
    w = e["inside_window"]
    if w is not None and not isinstance(w, bool):
        raise BundleRefused("earnings.inside_window must be true, false or null", rid)
    if d is None and w is not None:
        raise BundleRefused("earnings.inside_window must be null when next_report_date is null", rid)
    if e["source"] not in EARNINGS_SOURCES:
        raise BundleRefused(f"earnings.source must be one of {', '.join(EARNINGS_SOURCES)}", rid)
    return e


def _check_plan(plan, rid, direction=None, metric=None):
    if not isinstance(plan, dict):
        raise BundleRefused("plan must be an object (a complete structured plan is required)", rid)
    if extra := set(plan) - PLAN_KEYS:
        raise BundleRefused(f"plan has unknown key(s): {sorted(extra)}", rid)
    # stop and target are optional only for a relative claim (metric excess_return); otherwise required (registrar.md 3a)
    required = ("entry", "entry_window_sessions", "max_holding_days") if metric == "excess_return" else \
        ("entry", "stop", "target", "entry_window_sessions", "max_holding_days")
    for k in required:
        if k not in plan:
            raise BundleRefused(f"plan.{k} is missing (the plan is incomplete)", rid)
    for k, lo, hi in (("entry", 1, 3), ("exit", 0, 3)):
        v = plan.get(k, [])
        if not isinstance(v, list) or not lo <= len(v) <= hi:
            raise BundleRefused(f"plan.{k} must be a list of {lo} to {hi} conditions", rid)
        for c in v:
            _check_cond(c, f"plan.{k}", rid, entry=(k == "entry"))
    for k in ("stop", "target"):
        if k in plan:
            _check_cond(plan[k], f"plan.{k}", rid)
    if direction in DIRECTIONS:   # a long's stop is below the price and its target above; a short mirrors (registrar.md 3a)
        stop_ok, target_ok = (DOWN_TYPES, UP_TYPES) if direction == "long" else (UP_TYPES, DOWN_TYPES)
        if ("stop" in plan and plan["stop"]["type"] not in stop_ok) or ("target" in plan and plan["target"]["type"] not in target_ok):
            raise BundleRefused(f"plan.stop / plan.target of a {direction} must be {stop_ok} / {target_ok}", rid)
    w, m = plan["entry_window_sessions"], plan["max_holding_days"]
    if not _is_int(w) or not 1 <= w <= 20:
        raise BundleRefused("plan.entry_window_sessions must be an integer from 1 to 20", rid)
    if not _is_int(m) or not 1 <= m <= 90:
        raise BundleRefused("plan.max_holding_days must be an integer from 1 to 90", rid)


def _pos(v) -> bool:
    return _is_num(v) and v == v and v not in (float("inf"), float("-inf")) and v > 0


def _check_cond(c, where, rid, entry=False):
    """The same shape `labelling.simulate` demands, so an un-simulatable plan is refused here instead of being stored for good
    and failing at every `registrar track`."""
    if not isinstance(c, dict) or c.get("type") not in COND_TYPES:
        raise BundleRefused(f"{where}: a condition needs a known type", rid)
    if c["type"] in LEVEL_TYPES:
        if set(c) != {"type", "level"} or not _pos(c["level"]):
            raise BundleRefused(f"{where}: a {c['type']} condition is exactly {{type, level}} with a level above 0", rid)
    elif set(c) != {"type", "pct", "from"} or not _pos(c["pct"]) or c["from"] not in ("entry", "last_close"):
        raise BundleRefused(f"{where}: a {c['type']} condition is exactly {{type, pct, from}} with pct above 0 and from entry or last_close", rid)
    elif entry and c["from"] == "entry":
        raise BundleRefused(f"{where}: an entry condition cannot be a pct move from entry", rid)


def check_verdict(row: Row) -> dict:
    p, rid = row.payload, row.id
    if p["verdict"] not in VERDICTS:
        raise BundleRefused(f"verdict must be one of {', '.join(VERDICTS)}", rid)
    c = p["concerns"]
    if not isinstance(c, list) or any(not isinstance(x, str) for x in c):
        raise BundleRefused("concerns must be a list of texts", rid)
    if p["verdict"] != "approve" and not c:
        raise BundleRefused("a verdict other than approve needs concerns", rid)
    return {"version": p["version"], "content_hash": p["content_hash"], "verdict": p["verdict"], "concerns": c,
            "reasoning": _text(p["reasoning"], "reasoning", rid, cap=1000), "model": _text(p["model"], "model", rid, cap=80),
            "vendor": _text(p["vendor"], "vendor", rid, cap=200), "at": parse_time(p["at"], "verdict at", rid)}


def check_lifecycle(row: Row) -> dict:
    p, rid = row.payload, row.id
    if p["to_state"] not in STATES:
        raise BundleRefused(f"to_state {p['to_state']!r} is not a filed state", rid)
    if p["from_state"] not in FROM_STATES:
        raise BundleRefused(f"from_state {p['from_state']!r} is not a state", rid)
    if p["actor_role"] not in ROLES:
        raise BundleRefused("actor_role must be analyst, counsel or operator", rid)
    return {"version": p["version"], "content_hash": p["content_hash"], "from_state": p["from_state"], "to_state": p["to_state"],
            "actor_role": p["actor_role"], "note": _text(p["note"], "note", rid, required=False) or "",
            "at": parse_time(p["at"], "lifecycle at", rid)}
