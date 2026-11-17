-- S2: predictor-schema tables only (rebuildable research). No registrar-schema table is touched.
-- Trial log and holdout log are guarded against edit/delete even for predictor_app (they are the multiple-testing
-- and peeking record); predictions/splits stay rebuildable.

CREATE TABLE predictor.trials (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  predictor_id  text NOT NULL,
  version       text NOT NULL,
  params_hash   text NOT NULL,
  code_hash     text NOT NULL,
  params        jsonb NOT NULL,
  kind          text NOT NULL CHECK (kind IN ('replay', 'walkforward_train', 'walkforward_test', 'holdout')),
  replay_mode   text NOT NULL DEFAULT 'historic_approx' CHECK (replay_mode = 'historic_approx'),
  universe_hash text NOT NULL,
  window_start  date NOT NULL,
  window_end    date NOT NULL,
  result        jsonb NOT NULL DEFAULT '{}',
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE predictor.splits (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  set_name    text NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('train', 'test', 'holdout')),
  window_idx  integer NOT NULL,
  start_date  date NOT NULL,
  end_date    date NOT NULL CHECK (end_date >= start_date),
  detail      jsonb NOT NULL DEFAULT '{}',
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (set_name, kind, window_idx)
);

CREATE TABLE predictor.predictions (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id       bigint NOT NULL REFERENCES predictor.runs (id),
  predictor_id text NOT NULL,
  version      text NOT NULL,
  params_hash  text NOT NULL,
  code_hash    text NOT NULL,
  symbol       text NOT NULL,
  event_time   date NOT NULL,
  replay_mode  text NOT NULL DEFAULT 'historic_approx' CHECK (replay_mode = 'historic_approx'),
  data_quality text NOT NULL,
  thesis       jsonb NOT NULL,
  outcome      jsonb NOT NULL,
  rule_version text,
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE predictor.holdout_log (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  predictor_id text NOT NULL,
  version      text NOT NULL,
  reason       text NOT NULL CHECK (length(btrim(reason)) > 0),
  opened_by    text NOT NULL,
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (predictor_id, version)
);

-- edit/delete guards (the function lives in schema registrar; EXECUTE is granted to PUBLIC by 0001)
CREATE TRIGGER no_update_delete BEFORE UPDATE OR DELETE ON predictor.trials FOR EACH ROW EXECUTE FUNCTION registrar.forbid_change();
CREATE TRIGGER no_truncate BEFORE TRUNCATE ON predictor.trials FOR EACH STATEMENT EXECUTE FUNCTION registrar.forbid_change();
CREATE TRIGGER no_update_delete BEFORE UPDATE OR DELETE ON predictor.holdout_log FOR EACH ROW EXECUTE FUNCTION registrar.forbid_change();
CREATE TRIGGER no_truncate BEFORE TRUNCATE ON predictor.holdout_log FOR EACH STATEMENT EXECUTE FUNCTION registrar.forbid_change();

GRANT ALL ON ALL TABLES IN SCHEMA predictor TO predictor_app;
GRANT SELECT ON ALL TABLES IN SCHEMA predictor TO registrar_ro;
GRANT ALL ON ALL SEQUENCES IN SCHEMA predictor TO predictor_app;
