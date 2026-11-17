"""labelling imports nothing but the standard library and itself (no registrar, no predictor, no database)."""
import ast
import sys
from pathlib import Path

import labelling

ROOT = Path(labelling.__file__).parent


def test_only_stdlib_and_itself():
    seen = set()
    for path in ROOT.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                seen |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    seen.add(node.module.split(".")[0])
    assert seen, "no imports found: the check is broken"
    bad = {m for m in seen if m not in sys.stdlib_module_names and m != "labelling"}
    assert not bad, f"labelling must be stdlib only, found {sorted(bad)}"
    assert not ({"registrar", "predictor", "psycopg"} & seen)
