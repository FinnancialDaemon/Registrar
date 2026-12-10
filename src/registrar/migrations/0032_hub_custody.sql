-- Registrar-Hub role-level custody (plane=hub only; registrar-hub.md section 3; run as registrar_owner).
-- Until now ingest and tracking ran as registrar_app, which therefore read every base table, submitter rows included. From here:
--   registrar_filer   (the ingest job)             INSERT, SELECT on idea, draft, verdict, thesis_version, thesis_event, rejection, outbox; SELECT on hub_settings
--   registrar_tracker (tracking, gate and relay)   INSERT, SELECT on thesis_event, outcome, idea_grade, gate_snapshot, outbox, outbox_done;
--                                                   SELECT on idea, thesis_version, hub_settings
--   registrar_ro      (the reader)                 the public_* views, stats_idea_grade, reader_settings, public_gate_snapshot (unchanged; no base table)
--   registrar_app                                  NO right on any Hub base table (job_runs and meta, which carry no thesis data, stay as in v1.4)
-- No role holds UPDATE, DELETE or TRUNCATE anywhere (the append-only triggers say the same). job_runs: filer and tracker may INSERT, SELECT.
-- The two roles are made by scripts/create_pg_role.sql, which also calls registrar.grant_hub_custody() again (idempotent), so the order of
-- "create the roles" and "migrate" does not matter. The function is for the owner and the DBA; no job role can call it.
CREATE FUNCTION registrar.grant_hub_custody() RETURNS void LANGUAGE plpgsql AS $fn$
DECLARE
  base text[] := ARRAY['idea', 'draft', 'verdict', 'thesis_version', 'thesis_event', 'outcome', 'idea_grade', 'rejection', 'gate_snapshot',
                       'hub_settings', 'outbox', 'outbox_done'];
  t text;
BEGIN
  FOREACH t IN ARRAY base LOOP
    EXECUTE format('REVOKE ALL ON registrar.%I FROM registrar_app', t);
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'registrar_filer') THEN
    GRANT USAGE ON SCHEMA registrar TO registrar_filer;
    FOREACH t IN ARRAY base LOOP
      EXECUTE format('REVOKE ALL ON registrar.%I FROM registrar_filer', t);
    END LOOP;
    GRANT INSERT, SELECT ON registrar.idea, registrar.draft, registrar.verdict, registrar.thesis_version, registrar.thesis_event,
                            registrar.rejection, registrar.outbox, registrar.job_runs TO registrar_filer;
    GRANT SELECT ON registrar.hub_settings, registrar.meta, registrar.schema_migrations TO registrar_filer;
  ELSE
    RAISE NOTICE 'role registrar_filer does not exist yet: run scripts/create_pg_role.sql';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'registrar_tracker') THEN
    GRANT USAGE ON SCHEMA registrar TO registrar_tracker;
    FOREACH t IN ARRAY base LOOP
      EXECUTE format('REVOKE ALL ON registrar.%I FROM registrar_tracker', t);
    END LOOP;
    GRANT INSERT, SELECT ON registrar.thesis_event, registrar.outcome, registrar.idea_grade, registrar.gate_snapshot, registrar.outbox,
                            registrar.outbox_done, registrar.job_runs TO registrar_tracker;
    GRANT SELECT ON registrar.idea, registrar.thesis_version, registrar.hub_settings, registrar.meta, registrar.schema_migrations TO registrar_tracker;
  ELSE
    RAISE NOTICE 'role registrar_tracker does not exist yet: run scripts/create_pg_role.sql';
  END IF;
END
$fn$;
REVOKE ALL ON FUNCTION registrar.grant_hub_custody() FROM PUBLIC;
SELECT registrar.grant_hub_custody();
