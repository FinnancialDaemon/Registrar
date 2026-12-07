"""Dependency rule: registrar and labelling never import `predictor` (it is its own repository now); labelling imports no registrar;
no package imports another repo (they reach the feeders over REST)."""
import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
OTHER_REPOS = {"datafeeder", "newsfeeder", "eventhub", "analysts", "trading", "infrasetup"}
FORBIDDEN = {
    "registrar": {"predictor"} | OTHER_REPOS,
    "labelling": {"registrar", "predictor"} | OTHER_REPOS,
}


def imported_top_levels(pkg):
    found = []
    for path in (SRC / pkg).rglob("*.py"):
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found += [(path, a.name.split(".")[0]) for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.append((path, node.module.split(".")[0]))
    return found


@pytest.mark.unit
@pytest.mark.parametrize("pkg", sorted(FORBIDDEN))
def test_forbidden_imports(pkg):
    if not (SRC / pkg).is_dir():
        pytest.skip(f"{pkg} not built yet")
    bad = [(str(p.relative_to(SRC)), m) for p, m in imported_top_levels(pkg) if m in FORBIDDEN[pkg]]
    assert not bad, bad


@pytest.mark.unit
def test_checker_detects_a_violation(tmp_path, monkeypatch):
    """The test itself must be able to fail: a planted import is found."""
    import sys
    sys.modules[__name__]  # noqa: B018
    d = tmp_path / "registrar"
    d.mkdir()
    (d / "x.py").write_text("from predictor import y\nimport os\n")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path)
    assert ("predictor" in {m for _, m in imported_top_levels("registrar")})
