-- S6: the go-live gate, user attestations, and the provenance record per filed version. Run as registrar_owner.
-- Migration 0005 belongs to another change; nothing here depends on it.
-- Everything is append-only (privilege AND trigger via registrar.protect, like 0001/0004). Nothing is seeded:
-- the gate's criteria and every threshold are the user's.

-- created_at is set by the SERVER on every insert (a client can not backdate a gate); the check "gate recorded before the
-- first outcome it evaluates" compares this column with outcomes.ingest_time, which the server also stamps.
CREATE FUNCTION registrar.set_created_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.created_at := clock_timestamp();
  RETURN NEW;
END $$;
GRANT EXECUTE ON FUNCTION registrar.set_created_at() TO PUBLIC;

-- one row per gate; a change is a NEW row with a reason, never an edit; the latest row is the gate in force
CREATE TABLE registrar.gate (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  criteria_json jsonb NOT NULL CHECK (jsonb_typeof(criteria_json) = 'object'),
  content_hash  text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),   -- sha256 of the canonical criteria_json, verified at read
  reason        text NOT NULL CHECK (length(btrim(reason)) > 0)
);
CREATE TRIGGER stamp_created_at BEFORE INSERT ON registrar.gate FOR EACH ROW EXECUTE FUNCTION registrar.set_created_at();

-- the user's attestations for criteria no code can measure (role separation, alerts, two-vendor run, no open safety defect);
-- the latest row per (gate, criterion) counts, so a retraction is a new row with attested = false
CREATE TABLE registrar.gate_attestations (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  gate_id      bigint NOT NULL REFERENCES registrar.gate(id),
  criterion_id text NOT NULL CHECK (length(btrim(criterion_id)) > 0),
  attested     boolean NOT NULL,
  note         text NOT NULL CHECK (length(btrim(note)) > 0),     -- the user's own words
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- what provenance a filed version carried and which rule it was checked against (rules.provenance_required); one row per version
CREATE TABLE registrar.version_provenance (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id    bigint NOT NULL UNIQUE REFERENCES registrar.thesis_versions(id),
  rule_version  integer NOT NULL REFERENCES registrar.rules(version),
  required_json jsonb NOT NULL,          -- the field names this origin had to carry under that rule (may be empty)
  present_json  jsonb NOT NULL,          -- the provenance fields the bundle actually carried (names and values, ids and labels only)
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp()
);

SELECT registrar.protect('registrar.gate', false);
SELECT registrar.protect('registrar.gate_attestations');
SELECT registrar.protect('registrar.version_provenance');

REVOKE ALL ON registrar.gate, registrar.gate_attestations, registrar.version_provenance FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.gate, registrar.gate_attestations, registrar.version_provenance TO registrar_app;
GRANT SELECT ON registrar.gate, registrar.gate_attestations, registrar.version_provenance TO registrar_ro, predictor_app;
