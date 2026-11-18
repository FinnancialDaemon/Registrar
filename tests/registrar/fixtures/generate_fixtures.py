"""Regenerate analysts_bundle_full.json from the REAL Analysts store (read-only use of that repo, a temp home).

Run:  ~/FinnancialDaemon/Analysts/.venv/bin/python tests/registrar/fixtures/generate_fixtures.py
The output is `AnalystStore.pending_bundle()` as `analysts filing pending` prints it (keys sorted), with the random
instance id replaced by a fixed one (the id is not hashed, so the envelope stays valid). Tests never run this script.
"""
import copy
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ANALYSTS = Path.home() / "FinnancialDaemon" / "Analysts"
sys.path.insert(0, str(ANALYSTS / "src"))
sys.path.insert(0, str(ANALYSTS / "tests"))
from analysts.clock import FakeClock  # noqa: E402
from analysts.store import AnalystStore  # noqa: E402
from conftest import VALID  # noqa: E402

FIXED_ID = "an-" + "0123456789abcdef" * 2
OUT = Path(__file__).with_name("analysts_bundle_full.json")


def main():
    clock = FakeClock(datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc))
    with tempfile.TemporaryDirectory() as d:
        s = AnalystStore(Path(d) / "analysts.db", clock)
        s.set_setting("max_counsel_rounds", 3, actor="gen")
        s.set_setting("min_sample_n", 30, actor="gen")
        step = lambda m=10: clock.advance(timedelta(minutes=m))  # noqa: E731
        # thesis 1: analyst; two rounds; approved, presented, accepted
        t1 = s.draft(copy.deepcopy(VALID), author="analyst")
        s.request_counsel(t1["id"], actor="analyst"); step()
        s.counsel_verdict(t1["id"], version=1, content_hash=t1["content_hash"], verdict="require_changes",
                          concerns=["target too near the stop"], reasoning="widen the target", model="m1", vendor="vendor-b",
                          actor="counsel"); step()
        v2 = copy.deepcopy(VALID); v2["plan"]["target"] = {"type": "price_above", "level": 215.0}
        t1b = s.revise(t1["id"], v2, author="analyst"); step()
        s.request_counsel(t1["id"], actor="analyst"); step()
        s.counsel_verdict(t1["id"], version=2, content_hash=t1b["content_hash"], verdict="approve", concerns=[],
                          reasoning="holds up", model="m1", vendor="vendor-b", actor="counsel"); step()
        s.present(t1["id"], actor="operator", note="shown"); step()
        s.decide(t1["id"], decision="user_accepted", actor="operator", note="will act"); step()
        # thesis 2: a user idea, short, rejected
        u = copy.deepcopy(VALID)
        u.update({"subject": "AAPL", "direction": "short", "benchmark": "SPY", "origin": "user", "edge_assessment": "weak",
                  "trigger": {"kind": "idea", "ref": "evt-77"}, "confidence": "low",
                  "claim": "AAPL falls at least 3 percent over 10 sessions",
                  "success": {"metric": "return", "threshold_pct": 3.0, "window_sessions": 10},
                  "plan": {"entry": [{"type": "price_below", "level": 200.0}], "entry_window_sessions": 5,
                           "stop": {"type": "price_above", "level": 215.0}, "target": {"type": "price_below", "level": 185.0},
                           "max_holding_days": 20}})
        u["invalidation"] = "Close above 215"
        t2 = s.draft(u, author="user")
        s.request_counsel(t2["id"], actor="analyst"); step()
        s.counsel_verdict(t2["id"], version=1, content_hash=t2["content_hash"], verdict="reject", concerns=["no edge shown"],
                          reasoning="user idea without support", model="m1", vendor="vendor-b", actor="counsel"); step()
        # thesis 3: a draft withdrawn before any freeze (lifecycle row only)
        w = copy.deepcopy(VALID); w["subject"] = "MSFT"; w["benchmark"] = "SPY"
        t3 = s.draft(w, author="analyst")
        s.withdraw(t3["id"], note="changed my mind", actor="analyst")
        bundle = s.pending_bundle()
        s.close()
    bundle["envelope"]["instance_id"] = FIXED_ID
    OUT.write_text(json.dumps(bundle, sort_keys=True, indent=1, ensure_ascii=False) + "\n")
    print("rows:", bundle["envelope"]["count"], "->", OUT)


if __name__ == "__main__":
    main()
