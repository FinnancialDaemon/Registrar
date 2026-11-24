-- R-99 version identity: WHO wrote each frozen thesis version (the Analyst's vendor, model and prompt version), so hit rates can be
-- compared per Analyst version. Run as registrar_owner. Append-only; nothing existing is edited, rewritten or backfilled.
-- * The stamp arrives in the frozen_thesis payload as `analyst_identity`, OUTSIDE `content`, hence outside content_hash (the hash
--   identifies what Counsel judged and must not change with the model or prompt that wrote it); it is covered by bundle_sha256.
-- * It lives in its own table, one optional row per version (a separate table because thesis_versions is never altered).
--   Versions filed before this migration, and bundles that lack the stamp, have NO row: the view reads them as 'unknown'.
-- * status: declared (vendor and model declared by the person), partial (some), undeclared (none: values are NULL, never invented),
--   unknown (view only: no stamp was ever received). The values are the person's declaration, unverified, like Counsel's vendor.
-- * Enforced here, not only in the ingest code: the status rule (declared = vendor and model; partial = at least one of vendor, model,
--   prompt_version; undeclared = none), a pinned source, prompt_sha256 and prompt_files together, NFC text without control, format (Cf)
--   or line-separator characters, and a trigger: a row can be inserted only in the transaction that created its version (no hindsight
--   attribution). Limit: a version created in a SUBtransaction (savepoint) is refused; ingest uses one plain transaction.
-- New objects only (a table, a view, two functions, a trigger); no role is created or altered.

CREATE TABLE registrar.version_analyst_identity (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id     bigint NOT NULL UNIQUE REFERENCES registrar.thesis_versions(id),
  status         text NOT NULL CHECK (status IN ('declared', 'partial', 'undeclared')),
  vendor         text CHECK (vendor IS NULL OR length(vendor) <= 40),
  model          text CHECK (model IS NULL OR length(model) <= 80),
  prompt_version text CHECK (prompt_version IS NULL OR length(prompt_version) <= 80),
  prompt_sha256  text CHECK (prompt_sha256 IS NULL OR prompt_sha256 ~ '^[0-9a-f]{64}$'),
  prompt_files   jsonb NOT NULL DEFAULT '[]',
  stamp_source   text NOT NULL CHECK (length(stamp_source) <= 40),
  ingest_time    timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK (status <> 'undeclared' OR (vendor IS NULL AND model IS NULL AND prompt_version IS NULL)),
  CHECK (status <> 'declared' OR (vendor IS NOT NULL AND model IS NOT NULL)),
  CHECK (status <> 'partial' OR (vendor IS NOT NULL OR model IS NOT NULL OR prompt_version IS NOT NULL)),
  CHECK (stamp_source = 'person_declaration'),
  CHECK ((prompt_sha256 IS NULL) = (jsonb_typeof(prompt_files) = 'array' AND jsonb_array_length(prompt_files) = 0)),
  CHECK (jsonb_typeof(prompt_files) = 'array' AND jsonb_array_length(prompt_files) <= 20),
  CHECK (vendor IS NULL OR (vendor = normalize(vendor, NFC) AND vendor !~ '[\u0000-\u001f\u007f-\u009f\u00ad\u0600-\u0605\u061c\u06dd\u070f\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]')),
  CHECK (model IS NULL OR (model = normalize(model, NFC) AND model !~ '[\u0000-\u001f\u007f-\u009f\u00ad\u0600-\u0605\u061c\u06dd\u070f\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]')),
  CHECK (prompt_version IS NULL OR (prompt_version = normalize(prompt_version, NFC) AND prompt_version !~ '[\u0000-\u001f\u007f-\u009f\u00ad\u0600-\u0605\u061c\u06dd\u070f\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]'))
);

-- no hindsight attribution: the version row must have been created by the current transaction (its xmin is this transaction's id)
CREATE FUNCTION registrar.check_identity_same_txn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM registrar.thesis_versions v WHERE v.id = NEW.version_id AND v.xmin = pg_current_xact_id()::xid) THEN
    RAISE EXCEPTION 'analyst identity of version % can be recorded only in the same transaction that created the version', NEW.version_id
      USING ERRCODE = 'raise_exception';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER identity_same_txn BEFORE INSERT ON registrar.version_analyst_identity
  FOR EACH ROW EXECUTE FUNCTION registrar.check_identity_same_txn();

-- every version with its identity; 'unknown' where no stamp exists (read time, nothing stored)
CREATE VIEW registrar.version_analyst AS
SELECT v.id AS version_id, COALESCE(i.status, 'unknown') AS status, i.vendor, i.model, i.prompt_version, i.prompt_sha256,
       i.prompt_files, i.stamp_source
FROM registrar.thesis_versions v
LEFT JOIN registrar.version_analyst_identity i ON i.version_id = v.id;

SELECT registrar.protect('registrar.version_analyst_identity');

REVOKE ALL ON registrar.version_analyst_identity, registrar.version_analyst FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.version_analyst_identity TO registrar_app;
GRANT SELECT ON registrar.version_analyst_identity, registrar.version_analyst TO registrar_ro, predictor_app;
GRANT SELECT ON registrar.version_analyst TO registrar_app;
