-- S0 skeleton. Run by `registrar migrate` as registrar_owner (the roles come from scripts/create_pg_role.sql).
-- registrar = permanent, append-only (privileges revoked AND triggers that raise); predictor = rebuildable research.

CREATE SCHEMA IF NOT EXISTS predictor;

-- ---- append-only machinery -------------------------------------------------------------------------------------
CREATE FUNCTION registrar.forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '%.% is append-only: % is not allowed (corrections are new rows)', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'raise_exception';
END $$;

-- the client can never set or backdate ingest_time: the server overwrites it on every insert
CREATE FUNCTION registrar.set_ingest_time() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.ingest_time := clock_timestamp();
  RETURN NEW;
END $$;

-- attach all three guards to a registrar table (update/delete rows, truncate, and the ingest_time stamp)
CREATE FUNCTION registrar.protect(tbl regclass, stamp boolean DEFAULT true) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  EXECUTE format('CREATE TRIGGER no_update_delete BEFORE UPDATE OR DELETE ON %s FOR EACH ROW EXECUTE FUNCTION registrar.forbid_change()', tbl);
  EXECUTE format('CREATE TRIGGER no_truncate BEFORE TRUNCATE ON %s FOR EACH STATEMENT EXECUTE FUNCTION registrar.forbid_change()', tbl);
  IF stamp THEN
    EXECUTE format('CREATE TRIGGER stamp_ingest_time BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION registrar.set_ingest_time()', tbl);
  END IF;
END $$;

-- ---- registrar tables ------------------------------------------------------------------------------------------
-- filings: one row per Analysts outbox item ingested; idempotent by (instance_id, outbox_id). Columns beyond these
-- (versions, verdicts, evidence refs) arrive with S4 as new migrations.
CREATE TABLE registrar.filings (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instance_id   text NOT NULL,
  outbox_id     bigint NOT NULL,
  bundle_sha256 text NOT NULL CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
  payload       jsonb NOT NULL DEFAULT '{}',
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (instance_id, outbox_id)
);

CREATE TABLE registrar.job_runs (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job         text NOT NULL,
  started_at  timestamptz NOT NULL,
  finished_at timestamptz NOT NULL,
  status      text NOT NULL CHECK (status IN ('ok', 'fail', 'partial')),
  detail      jsonb NOT NULL DEFAULT '{}',
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---- predictor tables (rebuildable; no append-only guard) --------------------------------------------------------
CREATE TABLE predictor.runs (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind        text NOT NULL,
  params      jsonb NOT NULL DEFAULT '{}',
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE predictor.job_runs (LIKE registrar.job_runs INCLUDING ALL);

-- ---- guards on every registrar table (schema_migrations is created by the runner; no stamp: it has its own default) --
SELECT registrar.protect('registrar.filings');
SELECT registrar.protect('registrar.job_runs');
SELECT registrar.protect('registrar.schema_migrations', false);

-- ---- privileges ------------------------------------------------------------------------------------------------
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA registrar, predictor FROM PUBLIC;
GRANT USAGE ON SCHEMA registrar TO registrar_app, registrar_ro, predictor_app;
GRANT USAGE ON SCHEMA predictor TO registrar_app, registrar_ro, predictor_app;
GRANT EXECUTE ON FUNCTION registrar.forbid_change(), registrar.set_ingest_time() TO PUBLIC;
REVOKE EXECUTE ON FUNCTION registrar.protect(regclass, boolean) FROM PUBLIC;

-- registrar: the app role inserts and reads; nothing else, for the app, the predictor and the read-only role
REVOKE ALL ON ALL TABLES IN SCHEMA registrar FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.filings, registrar.job_runs TO registrar_app;
GRANT SELECT ON registrar.schema_migrations TO registrar_app;
GRANT SELECT ON ALL TABLES IN SCHEMA registrar TO registrar_ro, predictor_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA registrar GRANT SELECT ON TABLES TO registrar_ro, predictor_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA registrar GRANT INSERT, SELECT ON TABLES TO registrar_app;

-- predictor: full rights for predictor_app (tables and sequences), read for registrar_ro
REVOKE ALL ON ALL TABLES IN SCHEMA predictor FROM PUBLIC;
GRANT ALL ON ALL TABLES IN SCHEMA predictor TO predictor_app;
GRANT SELECT ON ALL TABLES IN SCHEMA predictor TO registrar_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA predictor GRANT ALL ON TABLES TO predictor_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA predictor GRANT ALL ON SEQUENCES TO predictor_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA predictor GRANT SELECT ON TABLES TO registrar_ro;
