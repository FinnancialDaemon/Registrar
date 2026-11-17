from . import null_random, rule_v0
from .contract import Predictor

REGISTRY = {p.id: p for p in (Predictor("rule_v0", "0.1", rule_v0.predict), Predictor("null_random", "0.1", null_random.predict))}


def get(pid: str) -> Predictor:
    if pid not in REGISTRY:
        raise ValueError(f"unknown predictor {pid!r}; one of {sorted(REGISTRY)}")
    return REGISTRY[pid]
