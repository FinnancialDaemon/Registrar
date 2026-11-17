"""null_random: the base rate. Random long entries on the same dates and universe, same plan parameters as rule_v0.
Seeded and stateless: the draw for (seed, symbol, date) is a hash, so reruns and any iteration order agree."""
import hashlib

from . import plan

REQUIRED = ("seed", "p") + plan.PLAN_KEYS


def _u(seed, symbol, as_of) -> float:
    h = hashlib.sha256(f"{seed}|{symbol}|{as_of.isoformat()}".encode()).digest()
    return int.from_bytes(h[:8], "big") / 2**64


def predict(bundle: dict, params: dict) -> list[dict]:
    plan.need(params, REQUIRED)
    if not bundle["bars"] or _u(params["seed"], bundle["symbol"], bundle["as_of"]) >= float(params["p"]):
        return []
    return [plan.thesis(bundle, params)]
