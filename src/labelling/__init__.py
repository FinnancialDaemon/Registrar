"""Pure labelling library: bars + plan + rule -> simulated fills, excursions, outcome label.

No database, no network, standard library only. Deterministic: the same inputs give a byte-identical
`Outcome.to_json()`. Every cost or label parameter is an input (`Rule`); nothing here is politics.
The rules implemented are the simulator and labeller of docs/registrar.md sections 6a and 7 and the
choices listed in `labelling.simulate` (module docstring).
"""
from .model import Bar, Fill, LabellingError, Outcome, Rule, Split, Success, bar
from .simulate import simulate
from . import hub_shadow

__all__ = ["Bar", "Fill", "LabellingError", "Outcome", "Rule", "Split", "Success", "bar", "simulate", "hub_shadow"]
