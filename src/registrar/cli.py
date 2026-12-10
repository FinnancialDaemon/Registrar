"""registrar CLI. Exit codes: 0 ok, 1 failed or refused, 2 usage.

  migrate | doctor
  filing ingest --from PATH [--receipts-out PATH]    PATH = a bundle file or a directory of *.json bundles
  filing status [--instance ID]
  gate release --instance ID --filing N --by NAME --reason TEXT    (a human at a terminal; releases a held verdict)
  rules show [--all] | add --from FILE [--note TEXT]
  thesis list [--instance ID] [--origin analyst|user|earnings_filter] [--subject S] [--action enter|wait|avoid|none]
  track [--rule-version N] [--rerun] [--instance ID]    simulate every filed version; cron, after the close
  label [--rule-version N] [--instance ID]               final labels into outcomes; cron, nightly
  order report --thesis REF [--version N] --kind entry|exit --side buy|sell --qty N --price P --at TIME [--fees F] [--broker B] [--note T]
  order void ID --reason T      (a person at a terminal)
  order list [--thesis REF]     REF = a lineage id or INSTANCE_ID:THESIS_ID; real fills the person reports (migration 0024)
  report weekly [--days N] [--rule-version N]     read-only (registrar_ro), plain text
Global: `--plane {registrar,hub}` (or REGISTRAR_PLANE; default registrar) selects the instance: the personal Registrar (above) or
Registrar-Hub (S13). `--instance` is NOT the plane: it filters by source Analysts instance_id. Under `--plane hub` only these exist:
  migrate | doctor | ingest [--desk DIR] | track | settings set KEY VALUE | settings show | gate-snapshot | serve | token create NAME --ttl D [--file PATH]|list|revoke|rotate NAME [--grace D] [--file PATH]|audit [--user NAME --json] | relay [--once]
and every other command exits 1 with `refused: plane=hub`. `ingest`/`settings` under plane registrar are refused the same way.
`track` takes its prices from an injectable source (`main(argv, source=...)`); there is no write route for agents here."""
import argparse
import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import bundle as B
from . import clock, config, doctor, filing, gate, orders, plane, prices, roles, rules, track
from . import hub_api, hub_auth, hub_bundle, hub_gate, hub_ingest, hub_relay, hub_repo, hub_settings, hub_track
from .migrate import migrate


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Usage(message)


def _parser() -> _Parser:
    p = _Parser(prog="registrar")
    p.add_argument("--plane", choices=list(plane.PLANES), help="instance: registrar (personal, default) or hub (Registrar-Hub, S13)")
    p.add_argument("--role-prefix", dest="role_prefix", help="setting role_prefix: database role names are PREFIX+owner|app|ro|release|predictor (e.g. registrar_personal_); default empty = plain names; also REGISTRAR_ROLE_PREFIX or the same key in <home>/secrets/db.env")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    sub.add_parser("doctor")
    sub.add_parser("migrate")
    f = sub.add_parser("filing").add_subparsers(dest="sub", required=True, parser_class=_Parser)
    fi = f.add_parser("ingest")
    fi.add_argument("--from", dest="src", required=True)
    fi.add_argument("--receipts-out")
    fs = f.add_parser("status")
    fs.add_argument("--instance")
    r = sub.add_parser("rules").add_subparsers(dest="sub", required=True, parser_class=_Parser)
    rs = r.add_parser("show"); rs.add_argument("--all", action="store_true")
    ra = r.add_parser("add"); ra.add_argument("--from", dest="src", required=True); ra.add_argument("--note", default="")
    t = sub.add_parser("thesis").add_subparsers(dest="sub", required=True, parser_class=_Parser)
    tl = t.add_parser("list")
    tl.add_argument("--instance"); tl.add_argument("--origin", choices=list(B.ORIGINS)); tl.add_argument("--subject")
    tl.add_argument("--action", choices=["enter", "wait", "avoid", "none"],
                    help="the representative version's recommendation.action (none = the content has no recommendation)")
    hi = sub.add_parser("ingest")      # Hub only: the Desk's filing outbox (IF-S24)
    hi.add_argument("--desk", help="directory holding outbox/ and receipts/ (default <home>/desk)")
    hs = sub.add_parser("settings").add_subparsers(dest="sub", required=True, parser_class=_Parser)   # Hub only: the owner's numbers
    hss = hs.add_parser("set"); hss.add_argument("key", choices=list(hub_settings.KEYS)); hss.add_argument("value")
    hs.add_parser("show")
    sv = sub.add_parser("serve")        # Hub only: the read API on loopback
    sv.add_argument("--host", default="127.0.0.1"); sv.add_argument("--port", type=int, default=8707)
    tk = sub.add_parser("token").add_subparsers(dest="sub", required=True, parser_class=_Parser)   # Hub only: read-API tokens
    tkc = tk.add_parser("create"); tkc.add_argument("name")
    tkc.add_argument("--ttl", required=True, help="REQUIRED, no default: for example 30d (maximum 90d)")
    tkc.add_argument("--file", help="write the token to this new file (mode 600) instead of printing it")
    tk.add_parser("list")
    tkr = tk.add_parser("revoke"); tkr.add_argument("selector")
    tkt = tk.add_parser("rotate"); tkt.add_argument("selector")
    tkt.add_argument("--grace", help="keep the old secret valid for this long, for example 1h (maximum 1d)")
    tkt.add_argument("--file", help="write the new token to this new file (mode 600) instead of printing it")
    tka = tk.add_parser("audit")
    tka.add_argument("--user", help="with --json: only the tokens of this user (names NAME or NAME.<anything>)")
    tka.add_argument("--json", action="store_true", help="with --user: a JSON list of that user's tokens, never a secret or a hash")
    rl = sub.add_parser("relay")        # Hub only: drain the outbox to EventHub (EVENTHUB_URL, EVENTHUB_TOKEN_FILE)
    rl.add_argument("--once", action="store_true", help="drain what is pending and exit (0 = nothing left, 1 = something stays queued)")
    sub.add_parser("gate-snapshot")     # Hub only: compute the go-live gate report and append a gate_snapshot row
    gate.add_parser(sub, _Parser)  # S6: gate set|show|attest|release|check
    tr = sub.add_parser("track-record")  # S5: read-only, registrar_ro only, JSON out
    tr.add_argument("--origin", choices=list(B.ORIGINS)); tr.add_argument("--instance"); tr.add_argument("--subject")
    tr.add_argument("--rule-version", type=int); tr.add_argument("--replay-mode", choices=["live_forward", "historic_approx"])
    tr.add_argument("--predictor"); tr.add_argument("--min-sample", type=int)
    tr.add_argument("--by-analyst-version", action="store_true", help="split cohorts by the Analyst version (vendor, model, prompt version/hash) that wrote the counted version; unstamped old versions are `unknown`")
    tr.add_argument("--has-provenance", action="append", metavar="FIELD", help="only theses that carry this provenance field (repeatable)")
    o = sub.add_parser("order").add_subparsers(dest="sub", required=True, parser_class=_Parser)
    orp = o.add_parser("report")
    orp.add_argument("--thesis", required=True); orp.add_argument("--version", type=int)
    orp.add_argument("--kind", required=True, choices=orders.KINDS); orp.add_argument("--side", required=True, choices=orders.SIDES)
    orp.add_argument("--qty", required=True); orp.add_argument("--price", required=True); orp.add_argument("--at", required=True)
    orp.add_argument("--fees", default="0"); orp.add_argument("--broker"); orp.add_argument("--note")
    ov = o.add_parser("void"); ov.add_argument("id", type=int); ov.add_argument("--reason", required=True)
    ol = o.add_parser("list"); ol.add_argument("--thesis")
    rw = sub.add_parser("report").add_subparsers(dest="sub", required=True, parser_class=_Parser).add_parser("weekly")
    rw.add_argument("--days", type=int, default=7); rw.add_argument("--rule-version", type=int)
    for name in ("track", "label"):
        s = sub.add_parser(name)
        s.add_argument("--rule-version", type=int); s.add_argument("--instance")
        if name == "track":
            s.add_argument("--rerun", action="store_true")
    return p


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


def _tty_confirm(prompt: str) -> str | None:
    """A line typed at the controlling terminal (/dev/tty), not stdin: None when there is no terminal to ask."""
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(prompt)
            tty.flush()
            return tty.readline().strip()
    except OSError:
        return None


def _app_dsn(role: str = "app") -> str:
    """The DSN of a job role, plane-checked. Under plane=hub the jobs have their own roles (migration 0032): `filer` and `tracker`;
    registrar_app is never a fallback for them (it holds no right on the Hub record)."""
    d = config.dsn(role)
    if not d:
        var, who = config.ROLE_VARS[role], roles.name(role)
        raise RuntimeError(f"set {var} ({who} connection string): env or <home>/secrets/db.env")
    try:
        c = psycopg.connect(d, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError:
        return d                  # unreachable: the command itself fails with the real error
    with c:
        plane.verify(c)           # a database made for the other plane is refused
    return d


def _ro_dsn() -> str:
    dsn = config.dsn("ro")
    if not dsn:
        raise RuntimeError(f"set REGISTRAR_RO_DSN ({roles.name('ro')} connection string): env or <home>/secrets/db.env")
    try:
        c = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError:
        return dsn
    with c:
        plane.verify(c)           # the read-only commands refuse a database made for the other plane too
    return dsn


def main(argv: list[str] | None = None, *, source=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        ns = _parser().parse_args(args)
    except _Usage as e:
        print(f"usage error: {e}\nusage: registrar migrate | doctor | filing ingest|status | rules show|add | thesis list | track | label"
              " | order report|void|list | report weekly", file=sys.stderr)
        return 2
    except SystemExit as e:  # -h
        return int(e.code or 0)
    ns.argv = args   # the command as run, for the audit columns of a real fill
    try:
        plane.use(plane.resolve(ns.plane))
        roles.use(roles.resolve(ns.role_prefix))
    except ValueError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    if not plane.command_allowed(plane.current(), ns.cmd):
        print(f"refused: plane={plane.current()} ({ns.cmd} does not exist on this plane)")
        return 1
    try:
        return _run(ns, source)
    except (plane.PlaneRefused, hub_settings.SettingMissing, hub_bundle.HubRejected, B.BundleRefused, gate.GateError, orders.OrderError, rules.RulesError, rules.NoRules, prices.PriceSourceError, RuntimeError, psycopg.Error, OSError, ValueError) as e:
        print(f"FAIL: {e.__class__.__name__}: {e}")
        return 1


def _run(ns, source) -> int:
    if ns.cmd == "doctor":
        results = doctor.run()
        for r in results:
            print(f"{r.status:4} {r.name}: {r.detail}")
        return 1 if any(r.status == "FAIL" for r in results) else 0
    if ns.cmd == "migrate":
        dsn = config.dsn("owner")
        if not dsn:
            print(f"FAIL: set REGISTRAR_OWNER_DSN ({roles.name('owner')} connection string)")
            return 1
        applied = migrate(dsn, plane.current())
        print(f"applied: {applied}" if applied else "up to date")
        return 0
    if ns.cmd == "ingest":
        src = source or prices.default_source()
        desk = Path(ns.desk).expanduser() if ns.desk else config.home() / "desk"
        rs = hub_ingest.ingest_dir(_app_dsn("filer"), desk, hub_ingest.calendar_from_source(src))
        print(hub_ingest.format_results(rs))
        return 1 if any(r.result.startswith("rejected") for r in rs) else 0
    if ns.cmd == "settings":
        if ns.sub == "set":
            odsn = config.dsn("owner")      # the owner's numbers: only the owner role writes them (migration 0029)
            if not odsn:
                print(f"FAIL: set REGISTRAR_OWNER_DSN ({roles.name('owner')} connection string): the owner's numbers are written by the owner role")
                return 1
            print(f"{ns.key} = {hub_settings.set_value(odsn, ns.key, ns.value)}")
        else:
            with psycopg.connect(_ro_dsn(), autocommit=True) as c:        # the reader's view of the latest values: no right on the base table is needed
                for k, v in hub_settings.show_reader(c).items():
                    print(f"{k} = {v if v is not None else 'UNSET'}")
        return 0
    if ns.cmd == "token":
        return _token(ns)
    if ns.cmd == "serve":
        ctx = hub_api.Ctx(repo=hub_repo.PgRepo(_ro_dsn()), auth_db=_auth_db(), clock=clock)
        srv = hub_api.make_server(ctx, ns.host, ns.port)
        print(f"registrar-hub read API on http://{ns.host}:{srv.server_address[1]} (read-only; Ctrl-C stops it)", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0
    if ns.cmd == "relay":
        return _relay(ns)
    if ns.cmd == "gate-snapshot":
        print(json.dumps(hub_gate.snapshot(_app_dsn("tracker")), sort_keys=True, indent=1))
        return 0
    if ns.cmd == "filing" and ns.sub == "ingest":
        return _ingest(ns)
    if ns.cmd == "filing" and ns.sub == "status":
        return _status(ns)
    if ns.cmd == "rules":
        return _rules(ns)
    if ns.cmd == "thesis":
        return _thesis_list(ns)
    if ns.cmd == "gate":
        return gate.run(ns, _app_dsn())
    if ns.cmd == "track-record":
        from . import track_record as TR  # read-only module; registrar_ro only
        dsn = _ro_dsn()
        print(json.dumps(TR.track_record(dsn, origin=ns.origin, instance_id=ns.instance, subject=ns.subject, rule_version=ns.rule_version,
                                         replay_mode=ns.replay_mode, predictor_id=ns.predictor, min_sample=ns.min_sample,
                                         provenance_present=ns.has_provenance, by_analyst_version=ns.by_analyst_version), sort_keys=True, indent=1))
        return 0
    if ns.cmd == "order":
        return _order(ns)
    if ns.cmd == "report":
        from . import weekly  # read-only module; registrar_ro only
        dsn = _ro_dsn()
        sys.stdout.write(weekly.weekly(dsn, days=ns.days, rule_version=ns.rule_version))
        return 0
    if ns.cmd == "track" and plane.current() == "hub":
        if ns.rule_version or ns.rerun or ns.instance:
            raise ValueError("under plane=hub, track takes no --rule-version, --rerun or --instance (the rule is hub-shadow-1)")
        res = hub_track.run_track(_app_dsn("tracker"), source or prices.default_source())
        print("track: " + json.dumps(res))
        print("gate: " + hub_gate.snapshot(_app_dsn("tracker"))["state"])     # a gate_snapshot row after every tracking run (registrar-hub.md section 7)
        return 1 if res["errors"] else 0
    if ns.cmd == "track":
        src = source or prices.default_source()
        res = track.run_track(_app_dsn(), src, rule_version=ns.rule_version, rerun=ns.rerun, instance_id=ns.instance)
        print("track: " + json.dumps(res))
        return 1 if res["errors"] else 0
    if ns.cmd == "label":
        res = track.run_label(_app_dsn(), rule_version=ns.rule_version, instance_id=ns.instance)
        print("label: " + json.dumps(res))
        return 0
    return 2


def _relay(ns) -> int:
    import threading
    url = (os.environ.get("EVENTHUB_URL") or "").strip()
    if not url:
        print("refused: set EVENTHUB_URL (plain http on loopback with a port, e.g. http://127.0.0.1:8704/v1) and EVENTHUB_TOKEN_FILE "
              "(a mode-600 file with the publish token of source `registrar`); nothing was sent")
        return 1
    tfile = (os.environ.get("EVENTHUB_TOKEN_FILE") or "").strip() or str(config.home() / "secrets" / "eventhub.token")
    store = hub_relay.PgOutbox(_app_dsn("tracker"))
    relay = hub_relay.Relay(store, clock, url=url, token_file=tfile, out=print)
    if not ns.once:
        stop = threading.Event()
        try:
            hub_relay.run_loop(relay, stop)
        except KeyboardInterrupt:
            stop.set()
        return 0
    while True:
        wait = relay.step()
        if wait > 0:
            left = len(store.next(1))
            print("relay: nothing pending" if not left else "relay: facts stay queued (receiver refused or unreachable); run again later")
            return 1 if left else 0


def _auth_db() -> Path:
    return config.home() / "secrets" / "api-auth.db"


def _write_token_file(path: Path, token: str, created: list):
    """Create `path` exclusively with mode 600 (never overwrites, never follows a symlink in the file name or the parent directory)
    and write the token to it. The parent is opened first without following a symlink and the file is created relative to it."""
    dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dfd)
    finally:
        os.close(dfd)
    created.append(path)         # this call made the file (the exclusive open succeeded): only now may a failure remove it
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
        f.flush()
        os.fsync(f.fileno())     # on disk before the database commits the new secret


_USER_RE = re.compile(r"[a-z][a-z0-9_-]{0,23}")


def _check_token_path(path: Path) -> Path:
    """Refuse a path with `..` or with a symlink in any existing ancestor (the path is judged without following links)."""
    if ".." in path.parts:
        raise hub_auth.AuthError(f"{path} contains '..'; give the real path")
    path = Path(os.path.abspath(path))
    for anc in [path.parent, *path.parent.parents]:
        if os.path.islink(anc):
            raise hub_auth.AuthError(f"{anc} is a symlink; give the real directory")
    return path


def _make_parents(parent: Path):
    """Create the missing ancestors one by one, each 0700 whatever the umask (existing ones are left as they are)."""
    missing = [a for a in [parent, *parent.parents] if not a.exists()]
    for d in reversed(missing):
        d.mkdir(mode=0o700)
        os.chmod(d, 0o700)


def _with_token_file(path: Path, call):
    """Run `call(deliver)` (a create or a rotate that passes `deliver` to the store). `deliver` writes the token to the new file inside the
    store's transaction. Whatever fails, before or after delivery (the write itself, the commit, anything), the file is removed IF this call
    created it; a file that already existed or that another process made is never touched."""
    created: list = []

    def deliver(tok):
        _make_parents(path.parent)
        _write_token_file(path, tok, created)
    try:
        return call(deliver)
    except BaseException:
        if created:
            try:
                path.unlink()
            except OSError:
                pass
        raise


def _token(ns) -> int:
    try:
        path = None
        if ns.sub == "audit" and (ns.json != (ns.user is not None)):
            print("usage error: token audit: --user NAME and --json go together", file=sys.stderr)
            return 2
        if ns.sub in ("create", "rotate") and ns.file is not None:
            if not ns.file.strip():
                raise hub_auth.AuthError("--file needs a path (an empty path would print the token; refused)")
            path = _check_token_path(Path(ns.file).expanduser())
            if os.path.lexists(path):
                raise hub_auth.AuthError(f"{path} already exists; remove it first" + (" or rotate the token" if ns.sub == "create" else ""))
            if os.path.islink(path.parent):
                raise hub_auth.AuthError(f"{path.parent} is a symlink; give the real directory")
        st = hub_auth.AuthStore(_auth_db(), clock)
        try:
            if ns.sub == "create":
                if path:
                    try:
                        _with_token_file(path, lambda deliver: st.create(ns.name, ttl=ns.ttl, deliver=deliver))
                    except OSError:
                        raise hub_auth.AuthError(f"cannot write the token file {path}; no token was created") from None
                    print(f"token {ns.name} written to {path} (mode 600); it is not shown")
                else:
                    print(st.create(ns.name, ttl=ns.ttl)[1])
                    print("this is the only time the token is shown; give it to its holder as a Bearer token (scope read)")
            elif ns.sub == "revoke":
                print(f"token {st.revoke(ns.selector)} revoked")
            elif ns.sub == "rotate" and path:
                try:
                    _with_token_file(path, lambda deliver: st.rotate(ns.selector, ns.grace if ns.grace is not None else timedelta(0), deliver=deliver))
                except OSError:
                    raise hub_auth.AuthError(f"cannot write the token file {path}; the token was not rotated") from None
                print(f"token {ns.selector} rotated; the new secret is in {path} (mode 600), it is not shown; the old secret "
                      + ("is dead now" if ns.grace is None else f"stays valid for {ns.grace}"))
            elif ns.sub == "rotate":
                print(st.rotate(ns.selector, ns.grace if ns.grace is not None else timedelta(0))[1])
                print("this is the only time the token is shown; the old secret " + ("is dead now" if ns.grace is None else f"stays valid for {ns.grace}"))
            elif ns.sub == "audit" and ns.json:
                if not _USER_RE.fullmatch(ns.user):
                    raise hub_auth.AuthError("bad user name: lowercase letters, digits, '-' or '_', starting with a letter, at most 24")
                now = clock.now()
                print(json.dumps([{"name": t.name, "status": t.status(now), "expires_at": t.expires_at.isoformat(), "calls": t.call_count,
                                   "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None}
                                  for t in st.list() if t.name == ns.user or t.name.startswith(ns.user + ".")], indent=1))
            elif ns.sub == "audit":
                for r in st.audit():
                    print(f"{r.at:%Y-%m-%d %H:%M:%S} {r.event:8} {'ok ' if r.ok else 'DENY'} {r.name or '-':16} {r.detail}")
            else:
                now = clock.now()
                for t in st.list():
                    print(f"{t.id}  {t.name:20} {','.join(t.scopes)}  {t.status(now):8} expires {t.expires_at:%Y-%m-%d}  calls={t.call_count}")
        finally:
            st.close()
    except hub_auth.AuthError as e:
        print(f"FAIL: {e}")
        return 1
    return 0


def _order(ns) -> int:
    if ns.sub == "report":
        r = orders.report(_app_dsn(), thesis=ns.thesis, version=ns.version, kind=ns.kind, side=ns.side, qty=ns.qty, price=ns.price,
                          at=ns.at, fees=ns.fees, broker=ns.broker, note=ns.note, argv=list(ns.argv))
        print(f"fill {r['id']} recorded: lineage {r['lineage_id']} version {r['version']} (relied hash {r['relied_content_hash'][:12]})")
        return 0
    if ns.sub == "void":
        if not _stdin_is_tty():   # corrections are the person's, at a terminal (registrar.md 4)
            print("REFUSED: `order void` needs a terminal (a person, not a pipe, cron or agent session)")
            return 1
        vid = orders.void(_app_dsn(), ns.id, ns.reason)
        print(f"fill {ns.id} voided (void row {vid}); report the correct fill again if there is one")
        return 0
    print(orders.format_listing(orders.listing(_app_dsn(), ns.thesis)))
    return 0


def _job(dsn, started, status, detail):
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO registrar.job_runs (job, started_at, finished_at, status, detail) VALUES ('filing_ingest',%s,%s,%s,%s)",
                  (started, clock.now(), status, Jsonb(detail)))


def _ingest(ns) -> int:
    src = Path(ns.src).expanduser()
    dsn = _app_dsn()
    if src.is_dir():
        files = sorted(src.glob("*.json"))
        if not files:
            print(f"no *.json bundles in {src}")
            return 0
    elif src.is_file():
        files = [src]
    else:
        raise ValueError(f"{src} is neither a file nor a directory")
    out = Path(ns.receipts_out).expanduser() if ns.receipts_out else None
    failed = 0
    for f in files:
        started = clock.now()
        data = f.read_bytes()
        try:
            r = filing.ingest(dsn, data)
        except B.BundleRefused as e:
            failed += 1
            print(f"REFUSED {f.name}: {e}")
            detail = {"file": f.name, "reason": str(e)[:300]}
            try:
                detail["instance_id"] = json.loads(data)["envelope"]["instance_id"]
            except Exception:  # noqa: BLE001
                pass
            _job(dsn, started, "fail", detail)
            continue
        _job(dsn, started, "ok", {"file": f.name, "instance_id": r.instance_id, "applied": len(r.applied), "duplicate": len(r.duplicate),
                                  "held": len(r.held), "bundle_sha256": r.bundle_sha256})
        rf = r.receipts_file()
        print(f"{f.name}: source {r.instance_id}: {len(r.applied)} applied, {len(r.duplicate)} duplicate, {len(r.held)} held, {len(rf['receipts'])} receipt(s)")
        for i, why in r.held:
            print(f"  held {i}: {why}")
        if out is not None:
            target = out / f"{f.stem}.receipts.json" if (src.is_dir() or out.is_dir()) else out
            target.write_text(json.dumps(rf, sort_keys=True, indent=1) + "\n")
            print(f"  receipts: {target}  (then: analysts filing confirm --receipts-file {target})")
        elif len(files) == 1:
            print(json.dumps(rf, sort_keys=True, indent=1))
    return 1 if failed else 0


def _status(ns) -> int:
    with psycopg.connect(_app_dsn(), autocommit=True) as c:
        where, a = ("WHERE instance_id = %s", (ns.instance,)) if ns.instance else ("", ())
        for inst, status, n in c.execute(f"SELECT instance_id, status, count(*) FROM registrar.filings {where} GROUP BY 1, 2 ORDER BY 1, 2", a):
            print(f"{inst}  {status}: {n}")
        held = c.execute("SELECT f.instance_id, f.outbox_id, f.reason FROM registrar.filings f WHERE f.status = 'held' "
                         "AND NOT EXISTS (SELECT 1 FROM registrar.filing_events e WHERE e.filing_id = f.id) "
                         + ("AND f.instance_id = %s " if ns.instance else "") + "ORDER BY 1, 2", a).fetchall()
        for inst, oid, why in held:
            print(f"held  {inst} {oid}: {why}")
    return 0


def _rules(ns) -> int:
    if ns.sub == "add":
        params = json.loads(Path(ns.src).expanduser().read_text())
        v = rules.add(_app_dsn(), params, ns.note)
        print(f"rules version {v} added")
        return 0
    with psycopg.connect(_app_dsn(), autocommit=True) as c:
        rows = c.execute("SELECT version, params, note, ingest_time FROM registrar.rules ORDER BY version " + ("" if ns.all else "DESC LIMIT 1")).fetchall()
        if not rows:
            print("no rules yet: `registrar rules add --from FILE` (every value is yours; there are no defaults)")
        for v, p, note, at in rows:
            print(f"version {v} ({at:%Y-%m-%d %H:%M}Z) {note}\n  {json.dumps(p, sort_keys=True)}")
    return 0


def _thesis_list(ns) -> int:
    where, a = [], []
    for col, val in (("instance_id", ns.instance), ("origin", ns.origin), ("subject", ns.subject)):
        if val:
            where.append(f"r.{col} = %s"); a.append(val)
    # recommendation.action of the representative version: an optional content key (no column), read from the content copy
    action_sql = "(SELECT tv.content_json->'recommendation'->>'action' FROM registrar.thesis_versions tv WHERE tv.id = r.version_id)"
    if ns.action == "none":
        where.append(f"{action_sql} IS NULL")
    elif ns.action:
        where.append(f"{action_sql} = %s"); a.append(ns.action)
    with psycopg.connect(_app_dsn(), autocommit=True) as c:
        for row in c.execute("SELECT r.lineage_id, r.instance_id, r.source_thesis_id, r.subject, r.origin, r.basis, "
                             "(SELECT count(*) FROM registrar.thesis_versions v WHERE v.lineage_id = r.lineage_id), "
                             "(SELECT p.present_json FROM registrar.version_provenance p WHERE p.version_id = r.version_id), "
                             f"{action_sql} FROM registrar.lineage_rep r "
                             + ("WHERE " + " AND ".join(where) if where else "") + " ORDER BY r.lineage_id", a):
            print(f"lineage {row[0]}  {row[1]}:{row[2]}  {row[3]:6} {row[4]:15} {row[5]:22} versions={row[6]}  "
                  f"provenance={','.join(sorted(row[7])) if row[7] else 'absent'}  action={row[8] or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
