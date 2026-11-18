"""Provenance of a filed thesis version, enforced at ingest by a STORED rule (rules.provenance_required); no default exists.

What the plan asks for (docs/plan_postgres_predictor_eval.md section 5): model, vendor, prompt version, Lens name and
version, predictor code hash. What `analysts-outbox/1` actually carries on a frozen thesis (docs/registrar.md 3a, section 16 here):
  * lens.name and lens.version, only when the Analyst recorded a Lens                      -> CARRIED
  * the Counsel verdict's model and vendor, on the VERDICT row (already required non-empty by bundle.check_verdict)
Nothing else: no analyst model, no analyst vendor, no prompt version on the thesis (the content key set is closed), and predictor
theses do not travel in this format at all. Those four names are in FIELDS so a rule can require them, and a rule that does refuses
every thesis of that origin with a message naming the gap. Nothing is guessed, inferred or filled in."""
from __future__ import annotations

FIELDS = ("lens_name", "lens_version", "analyst_model", "analyst_vendor", "prompt_version", "predictor_code_hash")
CARRIED = ("lens_name", "lens_version")
ORIGINS = ("analyst", "user")


class ProvenanceError(ValueError):
    pass


def validate_rule(v) -> dict:
    """{"analyst": [fields], "user": [fields]}: both origins stated (an empty list is an explicit, recorded 'no requirement')."""
    if not isinstance(v, dict) or set(v) != set(ORIGINS):
        raise ProvenanceError(f"provenance_required must be an object with exactly the keys {list(ORIGINS)} (each a list of fields; [] = none required)")
    for origin in ORIGINS:
        fields = v[origin]
        if not isinstance(fields, list) or any(not isinstance(f, str) for f in fields):
            raise ProvenanceError(f"provenance_required.{origin} must be a list of field names")
        if bad := [f for f in fields if f not in FIELDS]:
            raise ProvenanceError(f"provenance_required.{origin}: unknown field(s) {bad}; allowed: {list(FIELDS)}")
        if len(set(fields)) != len(fields):
            raise ProvenanceError(f"provenance_required.{origin} lists a field twice")
    return v


def extract(fields: dict) -> dict:
    """The provenance fields a checked frozen thesis (bundle.check_frozen output) actually carries; blanks are absent."""
    out = {}
    for name in CARRIED:
        v = fields.get(name)
        if v is not None and str(v).strip():
            out[name] = str(v)
    return out


def missing(origin: str, present: dict, rule: dict) -> list[str]:
    return [f for f in rule[origin] if f not in present]


def explain(absent: list[str]) -> str:
    gap = [f for f in absent if f not in CARRIED]
    msg = f"provenance missing: {', '.join(absent)}"
    if gap:
        msg += (f" ({', '.join(gap)} not carried by analysts-outbox/1: the format has no such field, so a rule requiring "
                "it refuses every thesis of that origin; relax the rule or extend the format)")
    return msg
