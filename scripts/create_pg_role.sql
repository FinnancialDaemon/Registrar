-- Registrar: DBA script that creates the seven PostgreSQL roles and the database. Idempotent.
--
-- Run as a superuser, from the shell (set_password prompts for each role's password, hidden, sent already hashed):
--
--   sudo -u postgres psql -X -d postgres -v dbname=registrar -v set_password=1 -f scripts/create_pg_role.sql
--
-- Variables (psql -v NAME=VALUE):
--   dbname          required  database the Registrar uses (created, owned by registrar_owner, if missing)
--   skip_create_db  optional  any value: do not create the database (it must exist)
--   set_password    optional  any value: prompt for the password of each of the seven roles. Passwords are never in
--                             a variable, a file or the command line; this script contains none.
--   connlimit       optional  CONNECTION LIMIT per role (default 20)
--
-- Roles (plan_postgres_predictor_eval.md section 2). None is superuser, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS.
--   registrar_owner  owns the database and both schemas; runs migrations (`registrar migrate`); no daemon uses it
--   registrar_app    INSERT and SELECT on schema registrar (append-only); the grants are made by the migration
--   registrar_ro     SELECT on both schemas (reports, MCP)
--   predictor_app    full rights on schema predictor only; SELECT on registrar
--   registrar_release  the ONLY role that can insert into registrar.filing_releases and registrar.filing_events (releasing a held
--                    Counsel verdict, `registrar gate release`); SELECT on what a release reads, INSERT on counsel_verdicts; nothing else.
--                    registrar_app has no INSERT on those two tables (migration 0022). Its grants are made here once the schema exists
--                    (re-run this script after `registrar migrate` if the role was created first) and by migration 0022 if the role exists.
--   registrar_filer   Registrar-Hub only (plane=hub databases, registrar-hub.md section 3): the ingest job (`registrar --plane hub ingest`). INSERT and SELECT
--                    on the record it writes; SELECT on the owner's numbers; never UPDATE or DELETE. After migration 0032 registrar_app has no right on
--                    the Hub base tables. Unused (and harmless) on a plane=registrar database.
--   registrar_tracker Registrar-Hub only: the tracking, gate and relay jobs. INSERT and SELECT on thesis_event, outcome, idea_grade, gate_snapshot, outbox,
--                    outbox_done, job_runs; SELECT on idea, thesis_version, hub_settings. Its grants are made by migration 0032 if the role exists,
--                    else by re-running this script after `registrar migrate --plane hub`.
--   (the Hub's reader is registrar_ro: it reads the public_* views only.)
-- Schemas, tables, triggers and grants are created by `registrar migrate` as registrar_owner, not here.

\set ON_ERROR_STOP on
\set QUIET on

\if :{?dbname}
\else
  \echo 'error: pass -v dbname=NAME'
  \quit
\endif
\if :{?connlimit}
\else
  \set connlimit 20
\endif

SELECT format('CREATE ROLE %I', r) FROM unnest(ARRAY['registrar_owner','registrar_app','registrar_ro','predictor_app','registrar_release','registrar_filer','registrar_tracker']) r
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) \gexec
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT %s',
              r, (:'connlimit')::int)
  FROM unnest(ARRAY['registrar_owner','registrar_app','registrar_ro','predictor_app','registrar_release','registrar_filer','registrar_tracker']) r \gexec

\if :{?skip_create_db}
\else
  SELECT format('CREATE DATABASE %I OWNER registrar_owner', :'dbname')
   WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname') \gexec
\endif
SELECT format('ALTER DATABASE %I OWNER TO registrar_owner', :'dbname') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'dbname') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO registrar_owner, registrar_app, registrar_ro, predictor_app, registrar_release, registrar_filer, registrar_tracker', :'dbname') \gexec

\if :{?set_password}
  \password registrar_owner
  \password registrar_app
  \password registrar_ro
  \password predictor_app
  \password registrar_release
  \password registrar_filer
  \password registrar_tracker
\endif

-- release role grants: only if the schema is already migrated (otherwise migration 0022 makes them when it runs)
\connect :"dbname"
SELECT 'GRANT USAGE ON SCHEMA registrar TO registrar_release' WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec
SELECT 'GRANT SELECT ON registrar.filings, registrar.filing_events, registrar.filing_releases, registrar.thesis_versions, registrar.lineages, registrar.counsel_verdicts TO registrar_release'
 WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec
SELECT 'GRANT INSERT ON registrar.filing_releases, registrar.filing_events, registrar.counsel_verdicts TO registrar_release'
 WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec

-- Hub custody grants: only on a migrated plane=hub database (migration 0032 made the function; the grants are idempotent)
SELECT 'SELECT registrar.grant_hub_custody()' WHERE to_regprocedure('registrar.grant_hub_custody()') IS NOT NULL \gexec

\unset QUIET
\echo 'done: seven roles exist and can connect to' :dbname
\echo 'Next: set REGISTRAR_OWNER_DSN and REGISTRAR_DSN in <home>/secrets/db.env (a Hub also REGISTRAR_FILER_DSN and REGISTRAR_TRACKER_DSN); put REGISTRAR_RELEASE_DSN ONLY in <home>/secrets/release.env (mode 600), never in db.env (see docs/usage.md 4a), then: registrar migrate; registrar doctor'
