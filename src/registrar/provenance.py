"""Provenance of a filed thesis version, enforced at ingest by a STORED rule (rules.provenance_required); no default exists.

What the plan asks for (docs/plan_postgres_predictor_eval.md section 5): model, vendor, prompt version, Lens name and
version, predictor code hash. What `analysts-outbox/1` actually carries on a frozen thesis (docs/registrar.md 3a, section 16 here):
  * lens.name and lens.version, only when the Analyst recorded a Lens                      -> CARRIED
  * the Counsel verdict's model and vendor, on the VERDICT row (already required non-empty by bundle.check_verdict)
Nothing else: no analyst model, no analyst vendor, no prompt version on the thesis (the content key set is closed), and predictor
theses do not travel in this format at all. Those four names are in FIELDS so a rule can require them, and a rule that does refuses
every thesis of that origin with a message naming the gap. Nothing is guessed, inferred or filled in."""
from __future__ import annotations

from .bundle import ORIGINS

FIELDS = ("lens_name", "lens_version", "analyst_model", "analyst_vendor", "prompt_version", "predictor_code_hash")
CARRIED = ("lens_name", "lens_version")
LEGACY_ORIGINS = ("analyst", "user")  # the keys of a rules row recorded before `earnings_filter` existed


class ProvenanceError(ValueError):
    pass


def validate_rule(v, *, stored: bool = False) -> dict:
    """{origin: [fields]}: a new rules row states every origin (an empty list is an explicit, recorded 'no requirement'). With
    `stored`, a row already recorded may instead hold only the two older keys: it stays readable and applies to those two as before,
    and ingest refuses a thesis of an origin it does not state."""
    shapes = (ORIGINS, LEGACY_ORIGINS) if stored else (ORIGINS,)
    if not isinstance(v, dict) or all(set(v) != set(s) for s in shapes):
        raise ProvenanceError(f"provenance_required must be an object with exactly the keys {list(ORIGINS)} (each a list of fields; [] = none required)")
    for origin in (o for o in ORIGINS if o in v):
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


def explain_unstated(origin: str, rule_version: int) -> str:
    return (f"rules version {rule_version} has no provenance_required.{origin} (recorded before that origin existed), so this {origin} "
            "thesis cannot be filed; the whole bundle is refused and nothing of it was stored. Run `registrar rules show`, save those "
            f'values to a file, add "{origin}": [] (or the fields you require) to provenance_required, run '
            "`registrar rules add --from FILE`, then ingest the same bundle again")
