"""Predictor contract: a pure predict(evidence_bundle, params) -> [plan-shaped thesis], with provenance."""
import hashlib
import inspect
import json
from dataclasses import dataclass
from typing import Callable

from . import plan as _plan


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


@dataclass(frozen=True)
class Predictor:
    id: str
    version: str
    fn: Callable          # fn(evidence_bundle, params) -> list of thesis dicts, pure

    @property
    def code_hash(self) -> str:
        return sha(inspect.getsource(inspect.getmodule(self.fn)) + inspect.getsource(_plan))

    @staticmethod
    def params_hash(params: dict) -> str:
        return sha(canonical(params))

    def predict(self, bundle: dict, params: dict) -> list[dict]:
        prov = {"predictor_id": self.id, "version": self.version, "params_hash": self.params_hash(params),
                "code_hash": self.code_hash}
        return [{**t, **prov} for t in self.fn(bundle, params)]
