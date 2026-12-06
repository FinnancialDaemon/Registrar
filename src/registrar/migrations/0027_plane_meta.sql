-- The plane record (registrar-hub.md section 2). `registrar migrate` writes the row (key 'plane', value 'registrar' or 'hub') in the
-- same transaction as this migration; a database refuses to open under the other plane. A database migrated before this file has no
-- row and counts as plane `registrar`. Append-only; only the owner (the migrator) can write it. Run as registrar_owner.
CREATE TABLE registrar.meta (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  key         text NOT NULL UNIQUE,
  value       text NOT NULL,
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT meta_plane CHECK (key <> 'plane' OR value IN ('registrar', 'hub'))
);
SELECT registrar.protect('registrar.meta');
REVOKE ALL ON registrar.meta FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT SELECT ON registrar.meta TO registrar_app, registrar_ro, predictor_app;
