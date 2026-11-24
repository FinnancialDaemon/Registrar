"""scripts/nightly.sh against stub `analysts` and `registrar` executables.

The stubs live in a temp dir and are reached only through ANALYSTS_BIN and
REGISTRAR_BIN (never PATH). Checked: the order and arguments of the calls,
the skip on an empty outbox, failure propagation, --dry-run, the lock and
the refusal when required environment is missing. No database, no
network."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "nightly.sh"
LOG_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ nightly: ")

ANALYSTS = '''#!{py}
"""Stub analysts: logs argv; filing pending prints a sorted envelope."""
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps(["analysts"] + args) + "\\n")
assert args[:2] == ["--home", os.environ["EXPECT_ANALYSTS_HOME"]], args
cmd = args[2:]
step = "pending" if cmd == ["filing", "pending"] else "confirm"
if os.environ.get("STUB_FAIL") == step:
    sys.exit(7)
if step == "pending":
    n = int(os.environ["STUB_COUNT"])
    rows = [{{"id": i, "thesis_id": 1, "kind": "lifecycle", "payload": {{}},
             "at": "2026-11-20T00:00:00Z"}} for i in range(1, n + 1)]
    env = {{"format": "analysts-outbox/1", "instance_id": "an-" + "0" * 32,
           "generated_at": "2026-11-21T00:00:00Z", "count": n,
           "first_id": 1 if n else None, "last_id": n if n else None,
           "bundle_sha256": "a" * 64}}
    print(json.dumps({{"envelope": env, "pending": rows}}, sort_keys=True))
else:
    assert cmd[:2] == ["filing", "confirm"] and cmd[2] == "--receipts-file"
    assert os.path.isfile(cmd[3]), cmd
'''

REGISTRAR = '''#!{py}
"""Stub registrar: logs argv; filing ingest writes a receipts file."""
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps(["registrar"] + args) + "\\n")
step = args[0] if args[0] in ("track", "label") else "ingest"
if os.environ.get("STUB_FAIL") == step:
    sys.exit(5)
assert os.environ["REGISTRAR_HOME"] == os.environ["EXPECT_REGISTRAR_HOME"]
if step == "ingest":
    assert args[:3] == ["filing", "ingest", "--from"] and args[4] == \\
        "--receipts-out", args
    assert os.path.isfile(args[3])
    with open(args[5], "w") as f:
        json.dump({{"source": "an-" + "0" * 32, "receipts": []}}, f)
'''


@pytest.fixture
def env(tmp_path):
    bins = tmp_path / "bins"
    bins.mkdir()
    for name, body in (("analysts", ANALYSTS), ("registrar", REGISTRAR)):
        p = bins / name
        p.write_text(body.format(py=sys.executable))
        p.chmod(0o755)
    for d in ("ahome", "rhome", "bundles"):
        (tmp_path / d).mkdir()
    return {
        "PATH": "/usr/bin:/bin",
        "ANALYSTS_BIN": str(bins / "analysts"),
        "REGISTRAR_BIN": str(bins / "registrar"),
        "ANALYSTS_HOME": str(tmp_path / "ahome"),
        "REGISTRAR_HOME": str(tmp_path / "rhome"),
        "BUNDLES_DIR": str(tmp_path / "bundles"),
        "REGISTRAR_DSN": "postgresql://stub",
        "EXPECT_ANALYSTS_HOME": str(tmp_path / "ahome"),
        "EXPECT_REGISTRAR_HOME": str(tmp_path / "rhome"),
        "STUB_LOG": str(tmp_path / "calls.jsonl"),
        "STUB_COUNT": "2",
    }


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def calls(env):
    p = Path(env["STUB_LOG"])
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines()]


def steps(env):
    out = []
    for c in calls(env):
        if c[0] == "analysts":
            out.append("pending" if c[4] == "pending" else "confirm")
        else:
            out.append(c[1] if c[1] in ("track", "label") else "ingest")
    return out


def test_full_run_in_order_with_real_arguments(env):
    r = run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert steps(env) == ["pending", "ingest", "confirm", "track", "label"]
    c = calls(env)
    home = ["--home", env["ANALYSTS_HOME"]]
    assert c[0] == ["analysts", *home, "filing", "pending"]
    bundle, receipts = c[1][4], c[1][6]
    assert c[1] == ["registrar", "filing", "ingest", "--from", bundle,
                    "--receipts-out", receipts]
    assert c[2] == ["analysts", *home, "filing", "confirm",
                    "--receipts-file", receipts]
    assert c[3] == ["registrar", "track"] and c[4] == ["registrar", "label"]
    bdir = Path(env["BUNDLES_DIR"])
    assert Path(bundle).parent == bdir and Path(receipts).parent == bdir
    assert re.fullmatch(r"bundle_\d{8}T\d{6}Z\.json", Path(bundle).name)
    assert json.loads(Path(bundle).read_text())["envelope"]["count"] == 2
    assert not (bdir / ".nightly.lock").exists()
    assert not list(bdir.glob("*.partial"))
    lines = r.stdout.splitlines()
    assert lines and all(LOG_RE.match(x) for x in lines)
    assert "count 2" in r.stdout and lines[-1].endswith("finished")


def test_empty_outbox_skips_ingest_and_confirm(env):
    env["STUB_COUNT"] = "0"
    r = run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert steps(env) == ["pending", "track", "label"]
    assert "skip ingest and confirm" in r.stdout
    assert not list(Path(env["BUNDLES_DIR"]).glob("receipts_*"))
    assert not list(Path(env["BUNDLES_DIR"]).glob("bundle_*"))
    assert "empty bundle deleted" in r.stdout


@pytest.mark.parametrize("fail,code,done", [
    ("pending", 7, ["pending", "track", "label"]),
    ("ingest", 5, ["pending", "ingest", "track", "label"]),
    ("confirm", 7, ["pending", "ingest", "confirm", "track", "label"]),
    ("track", 5, ["pending", "ingest", "confirm", "track", "label"]),
    ("label", 5, ["pending", "ingest", "confirm", "track", "label"]),
])
def test_a_failing_step_still_runs_track_and_label(env, fail, code, done):
    env["STUB_FAIL"] = fail
    r = run(env)
    assert r.returncode == code
    assert steps(env) == done
    assert f"FAILED {fail} (exit {code})" in r.stdout
    bdir = Path(env["BUNDLES_DIR"])
    assert not (bdir / ".nightly.lock").exists()
    assert not list(bdir.glob("*.partial"))
    if fail == "pending":
        assert not list(bdir.glob("bundle_*"))


def test_unreadable_envelope_is_refused_before_ingest(env, tmp_path):
    bad = tmp_path / "bins" / "analysts"
    bad.write_text("#!/bin/sh\necho 'not a bundle'\n")
    r = run(env)
    assert r.returncode == 1
    assert "does not start like an analysts-outbox/1 envelope" in r.stdout
    assert calls(env) == []


def test_dry_run_prints_the_steps_and_runs_nothing(env):
    r = run(env, "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(env) == []
    assert list(Path(env["BUNDLES_DIR"]).iterdir()) == []
    for i in range(1, 6):
        assert f"step {i}:" in r.stdout
    assert "filing pending" in r.stdout and "--receipts-file" in r.stdout
    assert env["ANALYSTS_HOME"] in r.stdout


@pytest.mark.parametrize("var", ["ANALYSTS_BIN", "REGISTRAR_BIN",
                                 "ANALYSTS_HOME", "REGISTRAR_HOME",
                                 "BUNDLES_DIR"])
def test_missing_required_environment_is_refused(env, var):
    for value in (None, ""):
        e = dict(env)
        if value is None:
            del e[var]
        else:
            e[var] = value
        for args in ((), ("--dry-run",)):
            r = run(e, *args)
            assert r.returncode == 1
            assert "required environment not set" in r.stdout
            assert var in r.stdout
    assert calls(env) == []


def test_dsn_from_env_or_db_env_else_refused(env):
    del env["REGISTRAR_DSN"]
    r = run(env)
    assert r.returncode == 1 and "REGISTRAR_DSN is not set" in r.stdout
    assert calls(env) == []
    secrets = Path(env["REGISTRAR_HOME"]) / "secrets"
    secrets.mkdir()
    (secrets / "db.env").write_text("REGISTRAR_DSN=postgresql://stub\n")
    r = run(env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_paths_must_exist(env, tmp_path):
    env["ANALYSTS_BIN"] = str(tmp_path / "nope")
    r = run(env)
    assert r.returncode == 1 and "not an executable" in r.stdout
    env["ANALYSTS_BIN"] = str(tmp_path / "bins" / "analysts")
    env["BUNDLES_DIR"] = str(tmp_path / "missing")
    r = run(env)
    assert r.returncode == 1 and "not a directory" in r.stdout


def test_a_held_lock_prevents_overlap(env):
    lock = Path(env["BUNDLES_DIR"]) / ".nightly.lock"
    lock.mkdir()
    (lock / "pid").write_text(str(os.getpid()))
    r = run(env)
    assert r.returncode == 1 and "another run holds" in r.stdout
    assert calls(env) == [] and lock.exists()


def test_a_stale_lock_is_taken_over(env):
    lock = Path(env["BUNDLES_DIR"]) / ".nightly.lock"
    lock.mkdir()
    (lock / "pid").write_text("999999")
    r = run(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "stale lock" in r.stdout and "taking it over" in r.stdout
    assert steps(env) == ["pending", "ingest", "confirm", "track", "label"]
    assert not lock.exists()


def test_a_second_run_in_the_same_second_never_overwrites_a_bundle(env, tmp_path):
    # review 2026-11-21: the names carry the UTC second only; a rerun within
    # it (e.g. right after a fast failure) must not replace the earlier
    # bundle or receipts. `date` is pinned by a stub first on PATH.
    fake = tmp_path / "fakebin"
    fake.mkdir()
    d = fake / "date"
    d.write_text('#!/bin/sh\ncase "$*" in *%Y%m%dT*) echo 20261121T000000Z ;; '
                 '*) echo 2026-11-21T00:00:00Z ;; esac\n')
    d.chmod(0o755)
    env["PATH"] = f"{fake}:{env['PATH']}"
    assert run(env).returncode == 0
    bundle = Path(env["BUNDLES_DIR"]) / "bundle_20261121T000000Z.json"
    first = bundle.read_bytes()
    env["STUB_COUNT"] = "3"
    before = len(calls(env))
    r = run(env)
    assert r.returncode == 1 and "already exists" in r.stdout
    assert bundle.read_bytes() == first
    assert len(calls(env)) == before            # nothing was run
    assert not (Path(env["BUNDLES_DIR"]) / ".nightly.lock").exists()


def test_usage_error():
    r = subprocess.run(["bash", str(SCRIPT), "--nope"], capture_output=True,
                       text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 2 and "usage" in r.stderr
