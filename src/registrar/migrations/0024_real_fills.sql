-- Real fills: what the person reports he executed BY HAND at the broker.
-- A first slice of registrar.md section 5 (real orders): fills only, each
-- linked to a thesis lineage and the version relied on. Not built here:
-- order rows with a status history, deviation codes, exit reasons and the
-- Operator path with --user-said audit (registrar.md 4, 5, 8).
-- Append-only (privilege AND trigger via registrar.protect, like 0004).
-- A wrong row is never edited: it is voided by a row in real_fill_voids,
-- then the correct fact is reported again. Run as registrar_owner.

CREATE TABLE registrar.real_fills (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  lineage_id    bigint NOT NULL REFERENCES registrar.lineages(id),
  version_id    bigint NOT NULL REFERENCES registrar.thesis_versions(id),
  relied_content_hash text NOT NULL
                CHECK (relied_content_hash ~ '^[0-9a-f]{64}$'),
  kind          text NOT NULL CHECK (kind IN ('entry', 'exit')),
  side          text NOT NULL CHECK (side IN ('buy', 'sell')),
  quantity      numeric(18,6) NOT NULL CHECK (quantity > 0),
  price         numeric(18,6) NOT NULL CHECK (price > 0),
  filled_at     timestamptz NOT NULL,
  fees          numeric(18,6) NOT NULL DEFAULT 0 CHECK (fees >= 0),
  broker        text CHECK (broker IS NULL OR length(broker) <= 100),
  note          text CHECK (note IS NULL OR length(note) <= 500),
  os_user       text,           -- the operating-system user (audit)
  argv          jsonb NOT NULL DEFAULT '[]',   -- the command as run (audit)
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- the version must belong to the lineage, and the relied hash must be its
CREATE FUNCTION registrar.check_real_fill() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM registrar.thesis_versions v
                 WHERE v.id = NEW.version_id
                   AND v.lineage_id = NEW.lineage_id
                   AND v.content_hash = NEW.relied_content_hash) THEN
    RAISE EXCEPTION 'version % is not a version of lineage % with hash %',
      NEW.version_id, NEW.lineage_id, NEW.relied_content_hash
      USING ERRCODE = 'raise_exception';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER real_fill_link BEFORE INSERT ON registrar.real_fills
  FOR EACH ROW EXECUTE FUNCTION registrar.check_real_fill();

-- void by append: one void per fill, with a reason
CREATE TABLE registrar.real_fill_voids (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  real_fill_id bigint NOT NULL UNIQUE REFERENCES registrar.real_fills(id),
  reason       text NOT NULL CHECK (length(btrim(reason)) > 0
                                    AND length(reason) <= 500),
  os_user      text,
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- the fills that count: not voided (read time, nothing stored)
CREATE VIEW registrar.active_real_fills AS
SELECT f.* FROM registrar.real_fills f
WHERE NOT EXISTS (SELECT 1 FROM registrar.real_fill_voids v
                  WHERE v.real_fill_id = f.id);

SELECT registrar.protect('registrar.real_fills');
SELECT registrar.protect('registrar.real_fill_voids');

REVOKE ALL ON registrar.real_fills, registrar.real_fill_voids,
  registrar.active_real_fills
  FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.real_fills, registrar.real_fill_voids
  TO registrar_app;
GRANT SELECT ON registrar.real_fills, registrar.real_fill_voids,
  registrar.active_real_fills TO registrar_ro, predictor_app;
GRANT SELECT ON registrar.active_real_fills TO registrar_app;
