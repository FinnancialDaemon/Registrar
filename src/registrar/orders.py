"""Real fills the person reports (`registrar order report|void|list`).

A first slice of registrar.md section 5: fills only, each linked to a
thesis lineage and the version relied on (migration 0024). The person
trades BY HAND; the Registrar only records what he reports and never
routes anything to a broker. Corrections are voids by append.

`check_fill` is pure (no database) and holds every rule:
  - entry side follows the thesis direction (long buys, short sells),
    an exit takes the other side;
  - quantity and price above 0, fees at or above 0, all finite;
  - filled_at is a time with a timezone, not before the version's
    freeze and not in the future;
  - an exit never exceeds the quantity still open in the lineage
    (active entries minus active exits);
  - an identical active report is refused (a retry cannot double-count).
"""
from __future__ import annotations

import getpass
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import clock, plane

KINDS = ("entry", "exit")
SIDES = ("buy", "sell")
MAX_BROKER, MAX_NOTE, MAX_REASON = 100, 500, 500
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
REF_RE = re.compile(r"^(an-[0-9a-f]{32}):(\d+)\Z")
QUANT = Decimal("0.000001")
LIMIT = Decimal("1e12")       # numeric(18,6): 12 digits before the point


class OrderError(ValueError):
    """A report refused: nothing is written."""


@dataclass(frozen=True)
class Fill:
    kind: str
    side: str
    quantity: Decimal
    price: Decimal
    filled_at: datetime
    fees: Decimal
    broker: str | None
    note: str | None


def entry_side(direction: str) -> str:
    if direction not in ("long", "short"):
        raise OrderError(f"unknown thesis direction {direction!r}")
    return "buy" if direction == "long" else "sell"


def expected_side(direction: str, kind: str) -> str:
    side = entry_side(direction)
    if kind == "entry":
        return side
    return "sell" if side == "buy" else "buy"


def parse_decimal(value, what: str, *, positive=True) -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise OrderError(f"{what} is not a number: {value!r}") from None
    if not d.is_finite():
        raise OrderError(f"{what} must be finite")
    if positive and d <= 0:
        raise OrderError(f"{what} must be above 0")
    if not positive and d < 0:
        raise OrderError(f"{what} must be 0 or more")
    if abs(d) >= LIMIT or d != d.quantize(QUANT):
        raise OrderError(f"{what} must have at most 12 digits before "
                         "and 6 after the point")
    return d


def parse_time(value: str, what: str = "--at") -> datetime:
    """ISO-8601 with a timezone (Z or an offset); returned in UTC."""
    if not isinstance(value, str) or not value.strip():
        raise OrderError(f"{what} needs a time")
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise OrderError(f"{what} is not an ISO-8601 time: "
                         f"{value!r}") from None
    if t.tzinfo is None:
        raise OrderError(f"{what} needs a timezone (Z or +HH:MM): "
                         f"{value!r}")
    return t.astimezone(timezone.utc)


def _text(value, what, cap):
    if value is None:
        return None
    if (not isinstance(value, str) or not value.strip()
            or len(value) > cap or CONTROL_RE.search(value)):
        raise OrderError(f"{what} must be text of at most {cap} "
                         "characters, no control characters")
    return value


def open_quantity(rows) -> Decimal:
    """Entries minus exits over ACTIVE (not voided) fill rows (dicts with
    kind, quantity and an optional `voided` flag)."""
    total = Decimal(0)
    for r in rows:
        if r.get("voided"):
            continue
        q = Decimal(str(r["quantity"]))
        total += q if r["kind"] == "entry" else -q
    return total


def check_fill(*, direction, frozen_at, now, kind, side, qty, price, at,
               fees="0", broker=None, note=None, rows=()) -> Fill:
    """Validate one report against the thesis and the lineage's earlier
    rows. Pure; raises OrderError with the reason."""
    if kind not in KINDS:
        raise OrderError(f"kind must be one of {', '.join(KINDS)}")
    if side not in SIDES:
        raise OrderError(f"side must be one of {', '.join(SIDES)}")
    want = expected_side(direction, kind)
    if side != want:
        raise OrderError(f"an {kind} of a {direction} thesis is a {want}, "
                         f"not a {side}")
    q = parse_decimal(qty, "--qty")
    p = parse_decimal(price, "--price")
    f = parse_decimal(fees, "--fees", positive=False)
    t = parse_time(at) if isinstance(at, str) else at
    if t.tzinfo is None:
        raise OrderError("--at needs a timezone")
    if t > now:
        raise OrderError(f"--at {t.isoformat()} is in the future")
    if t < frozen_at:
        raise OrderError(f"--at {t.isoformat()} is before the version was "
                         f"frozen ({frozen_at.isoformat()}): a fill cannot "
                         "rely on a thesis that did not exist yet")
    if kind == "exit":
        left = open_quantity(rows)
        if q > left:
            raise OrderError(f"exit quantity {q} exceeds the open quantity "
                             f"{left} of this thesis")
    fill = Fill(kind, side, q, p, t, f, _text(broker, "--broker", MAX_BROKER),
                _text(note, "--note", MAX_NOTE))
    for r in rows:
        if (not r.get("voided") and r["kind"] == kind and r["side"] == side
                and Decimal(str(r["quantity"])) == q
                and Decimal(str(r["price"])) == p
                and r["filled_at"] == t):
            raise OrderError(f"fill {r.get('id')} already reports this "
                             "(same kind, side, quantity, price and time)")
    return fill


def check_void_reason(reason) -> str:
    if reason is None:
        raise OrderError("--reason is required")
    return _text(reason, "--reason", MAX_REASON)


# ------------------------------------------------------------- database
def _resolve(c, ref: str, version: int | None, kind: str | None = None):
    """THESIS_REF = a lineage id or INSTANCE_ID:THESIS_ID. Default version:
    the lineage's representative (approved, else final verdict, else the
    latest filed); for an EXIT, the version of the lineage's first active
    entry fill (the representative can change, and an exit on another
    version would split the weekly group)."""
    ref = (ref or "").strip()
    if ref.isdigit():
        lin = c.execute("SELECT id FROM registrar.lineages WHERE id = %s",
                        (int(ref),)).fetchone()
    elif m := REF_RE.match(ref):
        lin = c.execute("SELECT id FROM registrar.lineages WHERE "
                        "instance_id = %s AND source_thesis_id = %s",
                        (m.group(1), int(m.group(2)))).fetchone()
    else:
        raise OrderError("--thesis is a lineage id or "
                         "INSTANCE_ID:THESIS_ID")
    if lin is None:
        raise OrderError(f"no thesis {ref}")
    lid = lin["id"]
    v = None
    if version is None and kind == "exit":
        v = c.execute(
            "SELECT v.* FROM registrar.real_fills f JOIN "
            "registrar.thesis_versions v ON v.id = f.version_id WHERE "
            "f.lineage_id = %s AND f.kind = 'entry' AND NOT EXISTS ("
            "SELECT 1 FROM registrar.real_fill_voids x WHERE "
            "x.real_fill_id = f.id) ORDER BY f.filled_at, f.id LIMIT 1",
            (lid,)).fetchone()
    if v is not None:
        pass
    elif version is None:
        v = c.execute("SELECT v.* FROM registrar.lineage_rep r JOIN "
                      "registrar.thesis_versions v ON v.id = r.version_id "
                      "WHERE r.lineage_id = %s", (lid,)).fetchone()
    else:
        v = c.execute("SELECT * FROM registrar.thesis_versions WHERE "
                      "lineage_id = %s AND version = %s",
                      (lid, version)).fetchone()
    if v is None:
        raise OrderError(f"thesis {ref} has no version {version}")
    return lid, v


def _version_hint(c, lid, at) -> str:
    try:
        t = parse_time(at) if isinstance(at, str) else at
        ok = [r["version"] for r in c.execute(
            "SELECT version FROM registrar.thesis_versions WHERE "
            "lineage_id = %s AND frozen_at <= %s ORDER BY version",
            (lid, t)).fetchall()]
    except Exception:  # noqa: BLE001
        return ""
    if not ok:
        return "; no version of this thesis was frozen by then"
    return ("; pass --version N to rely on a version frozen at or before "
            "--at (versions: " + ", ".join(map(str, ok)) + ")")


def _lock(c, lineage_id):
    """One writer per lineage (report AND void), held to the commit: the
    open quantity cannot race."""
    c.execute("SELECT pg_advisory_xact_lock(7352024, %s::int)",
              (lineage_id % 2_000_000_000,))


def _rows(c, lineage_id):
    return c.execute(
        "SELECT f.*, EXISTS (SELECT 1 FROM registrar.real_fill_voids x "
        "WHERE x.real_fill_id = f.id) AS voided FROM registrar.real_fills f "
        "WHERE f.lineage_id = %s ORDER BY f.id", (lineage_id,)).fetchall()


def report(dsn, *, thesis, kind, side, qty, price, at, fees="0",
           broker=None, note=None, version=None, argv=()) -> dict:
    plane.refuse_under_hub("order report")
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        with c.transaction():
            lid, v = _resolve(c, thesis, version, kind)
            _lock(c, lid)
            try:
                fill = check_fill(direction=v["direction"],
                                  frozen_at=v["frozen_at"], now=clock.now(),
                                  kind=kind, side=side, qty=qty, price=price,
                                  at=at, fees=fees, broker=broker, note=note,
                                  rows=_rows(c, lid))
            except OrderError as e:
                if "before the version was frozen" not in str(e):
                    raise
                raise OrderError(str(e) + _version_hint(c, lid, at)) from e
            new = c.execute(
                "INSERT INTO registrar.real_fills (lineage_id, version_id, "
                "relied_content_hash, kind, side, quantity, price, "
                "filled_at, fees, broker, note, os_user, argv) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (lid, v["id"], v["content_hash"], fill.kind, fill.side,
                 fill.quantity, fill.price, fill.filled_at, fill.fees,
                 fill.broker, fill.note, _os_user(), Jsonb(list(argv)))
            ).fetchone()
    return {"id": new["id"], "lineage_id": lid, "version": v["version"],
            "relied_content_hash": v["content_hash"]}


def void(dsn, fill_id: int, reason: str) -> int:
    plane.refuse_under_hub("order void")
    reason = check_void_reason(reason)
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        with c.transaction():
            f = c.execute("SELECT lineage_id FROM registrar.real_fills "
                          "WHERE id = %s", (fill_id,)).fetchone()
            if f is None:
                raise OrderError(f"no fill {fill_id}")
            _lock(c, f["lineage_id"])
            if c.execute("SELECT 1 FROM registrar.real_fill_voids WHERE "
                         "real_fill_id = %s", (fill_id,)).fetchone():
                raise OrderError(f"fill {fill_id} is already voided")
            rest = [r for r in _rows(c, f["lineage_id"])
                    if r["id"] != fill_id]
            left = open_quantity(rest)
            if left < 0:
                raise OrderError(
                    f"voiding fill {fill_id} would leave the open quantity "
                    f"at {left}: void the exits that rely on it first")
            return c.execute(
                "INSERT INTO registrar.real_fill_voids (real_fill_id, "
                "reason, os_user) VALUES (%s,%s,%s) RETURNING id",
                (fill_id, reason, _os_user())).fetchone()["id"]


def listing(dsn, thesis=None) -> list[dict]:
    plane.refuse_under_hub("order list")
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        where, args = "", ()
        if thesis:
            lid, _ = _resolve(c, thesis, None)
            where, args = "WHERE f.lineage_id = %s", (lid,)
        return c.execute(
            "SELECT f.id, f.lineage_id, l.instance_id, l.source_thesis_id, "
            "l.subject, v.version, f.kind, f.side, f.quantity, f.price, "
            "f.filled_at, f.fees, f.broker, f.note, x.reason AS void_reason "
            "FROM registrar.real_fills f "
            "JOIN registrar.lineages l ON l.id = f.lineage_id "
            "JOIN registrar.thesis_versions v ON v.id = f.version_id "
            "LEFT JOIN registrar.real_fill_voids x ON x.real_fill_id = f.id "
            + where + " ORDER BY f.lineage_id, f.filled_at, f.id",
            args).fetchall()


def format_listing(rows) -> str:
    """Plain text, one line per fill; voided rows are marked, never
    hidden."""
    if not rows:
        return "no real fills reported"
    out = []
    for r in rows:
        mark = f"  VOIDED: {r['void_reason']}" if r.get("void_reason") else ""
        out.append(
            f"fill {r['id']}  lineage {r['lineage_id']} "
            f"({r['instance_id']}:{r['source_thesis_id']} v{r['version']}) "
            f"{r['subject']} {r['kind']} {r['side']} {r['quantity']} @ "
            f"{r['price']} at "
            f"{r['filled_at'].astimezone(timezone.utc):%Y-%m-%d %H:%M}Z "
            f"fees {r['fees']}"
            + (f" broker {r['broker']}" if r.get("broker") else "")
            + mark)
    return "\n".join(out)


def _os_user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return None


__all__ = ["OrderError", "Fill", "check_fill", "open_quantity",
           "expected_side", "parse_time", "parse_decimal", "report", "void",
           "listing", "format_listing", "check_void_reason"]
