"""Plan section 3: no predictor module reads the feeders except through pit.py (the one helper)."""
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "predictor"
FORBIDDEN = re.compile(r"urllib|http\.client|requests|httpx|socket|8703|datafeeder|/v1/|Authorization", re.I)


@pytest.mark.unit
def test_only_pit_talks_to_the_feeder():
    mods = [p for p in SRC.rglob("*.py")]
    assert mods
    bad = [(p.name, m.group(0)) for p in mods if p.name != "pit.py" for m in [FORBIDDEN.search(p.read_text())] if m]
    assert not bad, bad


@pytest.mark.unit
def test_the_check_can_fail(tmp_path):
    f = tmp_path / "x.py"
    f.write_text("import urllib.request\n")
    assert FORBIDDEN.search(f.read_text())
    assert "asof" in (SRC / "pit.py").read_text()
