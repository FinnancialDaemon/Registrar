"""Filing ingest: an `analysts filing pending` bundle -> registrar.filings, lineages, versions, evidence refs, verdicts,
lifecycle and ONE simulated order per filed version (docs/registrar.md section 3a).

Rules kept here:
  * the envelope's instance id is the source key (no override);
  * idempotent by (instance_id, outbox id); a replay with the same row hash is `duplicate` (same receipt), another hash is `conflict`;
  * any tamper (envelope, hash, conflict, origin change, analysis_request, look-ahead...) refuses the WHOLE bundle: the work
    is one database transaction that is rolled back, nothing is archived;
  * a verdict whose version is not filed yet is `held` and applied later (a filing_event, never an update);
  * append-only: this module only INSERTs; evidence quotes are stripped before anything is stored and survive only in the archive;
  * it reads bundle bytes only.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import bundle as B
from . import clock, config, provenance
from .bundle import BundleRefused, Row

LOCK_KEY = 7_352_004  # advisory lock: one ingest at a time


def registrar_ref(instance_id: str, outbox_id: int, row_hash: str) -> str:
    return f"rg1:{instance_id}:{outbox_id}:{row_hash[:12]}"


@dataclass
class IngestResult:
    instance_id: str
    bundle_sha256: str
    applied: list = field(default_factory=list)       # outbox ids written now (incl. held rows applied now)
    duplicate: list = field(default_factory=list)
    held: list = field(default_factory=list)          # (outbox id, reason)
    receipts: list = field(default_factory=list)      # {"filing_id", "registrar_ref"}
    archive: Path | None = None

    def receipts_file(self) -> dict:
        return {"source": self.instance_id,
                "receipts": sorted(self.receipts, key=lambda r: r["filing_id"]),
                "held": [{"filing_id": i, "reason": r} for i, r in self.held],
                "refused": [],  # a refusal raises BundleRefused for the whole bundle
                "duplicate": len(self.duplicate), "bundle_sha256": self.bundle_sha256}


def ingest(dsn: str, data: bytes, *, home: Path | None = None) -> IngestResult:
    b = B.parse(data)
    res = IngestResult(b.instance_id, b.bundle_sha256)
    if not b.rows:
        return res
    now = clock.now()
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
        policy = _policy(conn)
        try:
            for row in b.rows:
                _process(conn, b, row, now, policy, res)
            _retry_held(conn, b, now, res, {r.id for r in b.rows})
            res.archive = _archive(b, home)
        except BundleRefused:
            conn.rollback()
            raise
        conn.commit()
    return res


def _archive(b: B.Bundle, home: Path | None) -> Path:
    d = (home or config.home()) / "filings"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"{b.bundle_sha256}.json"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(b.data)
    return path


def _policy(conn) -> dict:
    """The latest rules row: the lag limit and the provenance rule (both the user's; absent = None, never a default)."""
    row = conn.execute("SELECT version, params FROM registrar.rules ORDER BY version DESC LIMIT 1").fetchone()
    params = row[1] if row else {}
    lag = params.get("max_ingest_lag_hours")
    return {"rule_version": row[0] if row else None, "lag_hours": float(lag) if lag is not None else None,
            "provenance": params.get("provenance_required")}


def _status(conn, filing_id, base):
    ev = conn.execute("SELECT status FROM registrar.filing_events WHERE filing_id = %s ORDER BY id DESC LIMIT 1", (filing_id,)).fetchone()
    return ev[0] if ev else base


def _process(conn, b: B.Bundle, row: Row, now: datetime, policy: dict, res: IngestResult):
    inst = b.instance_id
    existing = conn.execute("SELECT id, row_hash, status FROM registrar.filings WHERE instance_id = %s AND outbox_id = %s",
                            (inst, row.id)).fetchone()
    if existing:
        fid, old_hash, base = existing
        if old_hash != row.row_hash:
            raise BundleRefused(f"conflict: filing {row.id} of {inst} was filed with another hash (tamper or a changed replay)", row.id)
        if _status(conn, fid, base) == "held":
            _apply_held(conn, fid, row.id, row.thesis_id, row.payload, inst, now, res, row_hash=row.row_hash, in_bundle=True)
        else:
            res.duplicate.append(row.id)
            res.receipts.append({"filing_id": row.id, "registrar_ref": registrar_ref(inst, row.id, row.row_hash)})
        return
    if row.kind == "frozen_thesis":
        _frozen(conn, b, row, now, policy, res)
    elif row.kind == "counsel_verdict":
        _verdict(conn, b, row, now, res)
    else:
        _lifecycle(conn, b, row, res)


def _insert_filing(conn, b, row: Row, now, status="applied", reason=None):
    payload = row.payload
    if row.kind == "frozen_thesis":
        payload = {**payload, "content": B.strip_quotes(payload["content"])}
    return conn.execute(
        "INSERT INTO registrar.filings (instance_id, outbox_id, bundle_sha256, payload, kind, source_thesis_id, row_hash, row_at, received_at, status, reason) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (b.instance_id, row.id, b.bundle_sha256, Jsonb(payload), row.kind, row.thesis_id, row.row_hash, row.at, now, status, reason)).fetchone()[0]


def _applied(res, b, row):
    res.applied.append(row.id)
    res.receipts.append({"filing_id": row.id, "registrar_ref": registrar_ref(b.instance_id, row.id, row.row_hash)})


def _lineage(conn, inst, thesis_id):
    return conn.execute("SELECT id, origin FROM registrar.lineages WHERE instance_id = %s AND source_thesis_id = %s", (inst, thesis_id)).fetchone()


def _frozen(conn, b, row: Row, now, policy, res):
    f = B.check_frozen(row)
    present = _check_provenance(f, policy, row.id)
    lag_hours = policy["lag_hours"]
    if f["frozen_at"] > now:
        raise BundleRefused(f"frozen_at {row.payload['frozen_at']} is after the Registrar's clock {now.isoformat()}", row.id)
    inst = b.instance_id
    lin = _lineage(conn, inst, row.thesis_id)
    if lin and lin[1] != f["origin"]:
        raise BundleRefused(f"origin changed within thesis {row.thesis_id}: {lin[1]} -> {f['origin']}", row.id)
    if lin and conn.execute("SELECT 1 FROM registrar.thesis_versions WHERE lineage_id = %s AND version = %s", (lin[0], f["version"])).fetchone():
        raise BundleRefused(f"conflict: version {f['version']} of thesis {row.thesis_id} is already filed", row.id)
    fid = _insert_filing(conn, b, row, now)
    if lin:
        lid = lin[0]
    else:
        lid = conn.execute("INSERT INTO registrar.lineages (instance_id, source_thesis_id, subject, origin, first_filing_id) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                           (inst, row.thesis_id, f["subject"], f["origin"], fid)).fetchone()[0]
    lag = int((now - f["frozen_at"]).total_seconds())
    vid = conn.execute(
        "INSERT INTO registrar.thesis_versions (lineage_id, version, filing_id, frozen_at, as_of, content_hash, subject, instrument, direction, benchmark, "
        "horizon_sessions, success_json, plan_json, confidence, edge_assessment, trigger_kind, trigger_ref, lens_name, lens_version, data_quality_json, "
        "claim, invalidation, rationale, risks_json, content_json, shadow_track_sent, received_at, lag_seconds, late_filed) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (lid, f["version"], fid, f["frozen_at"], f["as_of"], f["content_hash"], f["subject"], f["instrument"], f["direction"], f["benchmark"],
         f["horizon_sessions"], Jsonb(f["success"]), Jsonb(f["plan"]), f["confidence"], f["edge_assessment"], f["trigger_kind"], f["trigger_ref"],
         f["lens_name"], f["lens_version"], Jsonb(f["data_quality"]), f["claim"], f["invalidation"], f["rationale"],
         Jsonb(f["risks"]) if f["risks"] is not None else None, Jsonb(f["content"]), f["shadow_track"], now, lag,
         None if lag_hours is None else lag > lag_hours * 3600)).fetchone()[0]
    conn.execute("INSERT INTO registrar.version_provenance (version_id, rule_version, required_json, present_json) VALUES (%s,%s,%s,%s)",
                 (vid, policy["rule_version"], Jsonb(policy["provenance"][f["origin"]]), Jsonb(present)))
    for e in f["evidence"]:
        conn.execute("INSERT INTO registrar.evidence (version_id, source, ref, known_at, time_estimated, what) VALUES (%s,%s,%s,%s,%s,%s)",
                     (vid, e["source"], e["ref"], e["known_at"], e["time_estimated"], e["what"]))
    # every filed version is shadow-tracked, whatever shadow_track says (false is recorded as an anomaly)
    conn.execute("INSERT INTO registrar.sim_orders (version_id, side) VALUES (%s,%s)", (vid, "buy" if f["direction"] == "long" else "sell"))
    _applied(res, b, row)


def _check_provenance(f: dict, policy: dict, row_id: int) -> dict:
    """Refuse the whole bundle when the user's provenance rule is not stored, or the thesis lacks a field it requires."""
    rule = policy["provenance"]
    if rule is None:
        raise BundleRefused("no provenance rule is stored (rules.provenance_required): a frozen thesis cannot be filed until you state "
                            "which provenance each origin must carry ([] for both is allowed, and is recorded)", row_id)
    present = provenance.extract(f)
    if absent := provenance.missing(f["origin"], present, rule):
        raise BundleRefused(provenance.explain(absent), row_id)
    return present


def _find_version(conn, inst, thesis_id, version):
    return conn.execute("SELECT v.id, v.content_hash, v.frozen_at, l.id FROM registrar.thesis_versions v JOIN registrar.lineages l ON l.id = v.lineage_id "
                        "WHERE l.instance_id = %s AND l.source_thesis_id = %s AND v.version = %s", (inst, thesis_id, version)).fetchone()


def _verdict_checks(conn, inst, row_id, thesis_id, payload_row: Row, now):
    """-> (fields, version row or None). Refuses on a hash or time that cannot be right."""
    fields = B.check_verdict(payload_row)
    v = _find_version(conn, inst, thesis_id, fields["version"])
    if v is None:
        return fields, None
    if v[1] != fields["content_hash"]:
        raise BundleRefused(f"verdict content_hash differs from the filed hash of version {fields['version']}", row_id)
    if fields["at"] < v[2]:
        raise BundleRefused(f"verdict at {payload_row.payload['at']} is before the version's frozen_at (look-ahead)", row_id)
    if fields["at"] > now:
        raise BundleRefused("verdict at is after the Registrar's clock", row_id)
    return fields, v


def _write_verdict(conn, inst, fid, outbox_id, fields, v):
    rnd = conn.execute("SELECT count(*) FROM registrar.counsel_verdicts c JOIN registrar.thesis_versions tv ON tv.id = c.version_id "
                       "JOIN registrar.filings f ON f.id = c.filing_id WHERE tv.lineage_id = %s AND f.outbox_id < %s", (v[3], outbox_id)).fetchone()[0] + 1
    conn.execute("INSERT INTO registrar.counsel_verdicts (version_id, filing_id, round, at, verdict, concerns_json, reasoning, model, vendor, content_hash) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (v[0], fid, rnd, fields["at"], fields["verdict"], Jsonb(fields["concerns"]), fields["reasoning"], fields["model"], fields["vendor"], fields["content_hash"]))


def _verdict(conn, b, row: Row, now, res):
    fields, v = _verdict_checks(conn, b.instance_id, row.id, row.thesis_id, row, now)
    if v is None:
        reason = f"version {fields['version']} of thesis {row.thesis_id} is not filed yet"
        _insert_filing(conn, b, row, now, "held", reason)
        res.held.append((row.id, reason))
        return
    fid = _insert_filing(conn, b, row, now)
    _write_verdict(conn, b.instance_id, fid, row.id, fields, v)
    _applied(res, b, row)


def _apply_held(conn, fid, outbox_id, thesis_id, payload, inst, now, res, *, row_hash, in_bundle):
    row = Row(outbox_id, thesis_id, "counsel_verdict", payload, B.parse_time(payload["at"], "at"), row_hash)
    fields, v = _verdict_checks(conn, inst, outbox_id, thesis_id, row, now)
    if v is None:
        if in_bundle:
            res.held.append((outbox_id, f"version {fields['version']} of thesis {thesis_id} is still not filed"))
        return
    _write_verdict(conn, inst, fid, outbox_id, fields, v)
    conn.execute("INSERT INTO registrar.filing_events (filing_id, at, status, reason) VALUES (%s,%s,'applied',%s)", (fid, now, "version filed"))
    res.applied.append(outbox_id)
    res.receipts.append({"filing_id": outbox_id, "registrar_ref": registrar_ref(inst, outbox_id, row_hash)})


def _retry_held(conn, b, now, res, in_bundle_ids):
    """Held rows that are not in this bundle: apply them if their freeze arrived now."""
    rows = conn.execute("SELECT f.id, f.outbox_id, f.source_thesis_id, f.payload, f.row_hash FROM registrar.filings f "
                        "WHERE f.instance_id = %s AND f.status = 'held' AND f.kind = 'counsel_verdict' "
                        "AND NOT EXISTS (SELECT 1 FROM registrar.filing_events e WHERE e.filing_id = f.id) ORDER BY f.outbox_id", (b.instance_id,)).fetchall()
    for fid, oid, tid, payload, rh in rows:
        if oid in in_bundle_ids:
            continue
        _apply_held(conn, fid, oid, tid, payload, b.instance_id, now, res, row_hash=rh, in_bundle=False)


def _lifecycle(conn, b, row: Row, res):
    f = B.check_lifecycle(row)
    inst = b.instance_id
    v = _find_version(conn, inst, row.thesis_id, f["version"])
    if v is not None and v[1] != f["content_hash"]:
        raise BundleRefused(f"lifecycle content_hash differs from the filed hash of version {f['version']}", row.id)
    lin = _lineage(conn, inst, row.thesis_id)
    fid = _insert_filing(conn, b, row, clock.now())
    conn.execute("INSERT INTO registrar.lifecycle (lineage_id, instance_id, source_thesis_id, version, version_filed, content_hash, from_state, to_state, actor_role, note, at, filing_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (lin[0] if lin else None, inst, row.thesis_id, f["version"], v is not None, f["content_hash"], f["from_state"], f["to_state"],
                  f["actor_role"], f["note"], f["at"], fid))
    _applied(res, b, row)
