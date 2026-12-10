-- Registrar: DBA script that creates the PostgreSQL roles and the database. Idempotent.
-- Plain mode (no role_prefix): seven roles, for the Registrar-Hub and the shared Registrar. Prefixed mode (-v role_prefix=NAME): five roles
-- named NAME_*, for a second Registrar on the same PostgreSQL service (the personal Registrar, database registrar_personal).
--
-- Run as a superuser, from the shell (set_password prompts for each role's password, hidden, sent already hashed):
--
--   sudo -u postgres psql -X -d postgres -v dbname=registrar -v set_password=1 -f scripts/create_pg_role.sql
--   psql -X -d postgres -v dbname=registrar_personal -v role_prefix=registrar_personal -v set_password=1 -f scripts/create_pg_role.sql
--
-- Variables (psql -v NAME=VALUE):
--   dbname          required  database the Registrar uses (created, owned by the owner role, if missing)
--   role_prefix     optional  lowercase letters, digits and '_' (starts with a letter, at most 40 characters): prefixed mode, see below.
--                             Without it the script behaves exactly as before (plain names, seven roles).
--   skip_create_db  optional  any value: do not create the database (it must exist)
--   set_password    optional  any value: prompt for the password of each role. Passwords are never in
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
-- Prefixed mode (-v role_prefix=registrar_personal): FIVE roles, the same rights each, with the prefix in place of "registrar" (owner, app, ro,
--   release) and predictor_app becoming PREFIX_predictor: registrar_personal_owner, _app, _ro, _release, _predictor. NO filer or tracker role and
--   no Hub custody grants (the personal Registrar is not a Hub). The personal files are ~/FinnDaemon/var/registrar/secrets/db.env and release.env;
--   the DSN variable names stay REGISTRAR_*_DSN. The prefix is refused (exit status 3) when it is invalid or any NAME_owner|app|ro|release|predictor equals a plain role name
--   (so `registrar` and `predictor` are refused). Registrar side: the setting `role_prefix` (note the closing underscore: `registrar_personal_`) via `registrar --role-prefix`, REGISTRAR_ROLE_PREFIX or db.env makes `registrar migrate`, the migrations and `doctor` use these names.
-- Schemas, tables, triggers and grants are created by `registrar migrate` as the owner role, not here.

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

-- role names: plain (default) or prefixed
\if :{?role_prefix}
  SELECT (:'role_prefix' ~ '^[a-z][a-z0-9_]{0,39}$'
          AND NOT (ARRAY[:'role_prefix' || '_owner', :'role_prefix' || '_app', :'role_prefix' || '_ro', :'role_prefix' || '_release', :'role_prefix' || '_predictor']
                   && ARRAY['registrar_owner','registrar_app','registrar_ro','predictor_app','registrar_release','registrar_filer','registrar_tracker'])) AS prefix_ok \gset
  \if :prefix_ok
  \else
    -- a real error (exit status 3 under ON_ERROR_STOP), not an echo: nothing below runs
    DO $$ BEGIN RAISE EXCEPTION 'role_prefix must be lowercase letters, digits or _, start with a letter, be at most 40 characters, and must not make any plain role name (registrar_*, predictor_app)'; END $$;
  \endif
  \set r_owner :role_prefix _owner
  \set r_app :role_prefix _app
  \set r_ro :role_prefix _ro
  \set r_pred :role_prefix _predictor
  \set r_rel :role_prefix _release
  \set rolelist :r_owner ',' :r_app ',' :r_ro ',' :r_pred ',' :r_rel
  \set nroles five
\else
  \set r_owner registrar_owner
  \set r_app registrar_app
  \set r_ro registrar_ro
  \set r_pred predictor_app
  \set r_rel registrar_release
  \set rolelist registrar_owner,registrar_app,registrar_ro,predictor_app,registrar_release,registrar_filer,registrar_tracker
  \set nroles seven
\endif

SELECT format('CREATE ROLE %I', r) FROM unnest(string_to_array(:'rolelist', ',')) r
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) \gexec
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT %s',
              r, (:'connlimit')::int)
  FROM unnest(string_to_array(:'rolelist', ',')) r \gexec

\if :{?skip_create_db}
\else
  SELECT format('CREATE DATABASE %I OWNER %I', :'dbname', :'r_owner')
   WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname') \gexec
\endif
SELECT format('ALTER DATABASE %I OWNER TO %I', :'dbname', :'r_owner') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'dbname') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %s', :'dbname', (SELECT string_agg(quote_ident(r), ', ') FROM unnest(string_to_array(:'rolelist', ',')) r)) \gexec

\if :{?set_password}
  \password :"r_owner"
  \password :"r_app"
  \password :"r_ro"
  \password :"r_pred"
  \password :"r_rel"
  \if :{?role_prefix}
  \else
    \password registrar_filer
    \password registrar_tracker
  \endif
\endif

-- release role grants: only if the schema is already migrated (otherwise migration 0022 makes them when it runs)
\connect :"dbname"
SELECT format('GRANT USAGE ON SCHEMA registrar TO %I', :'r_rel') WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec
SELECT format('GRANT SELECT ON registrar.filings, registrar.filing_events, registrar.filing_releases, registrar.thesis_versions, registrar.lineages, registrar.counsel_verdicts TO %I', :'r_rel')
 WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec
SELECT format('GRANT INSERT ON registrar.filing_releases, registrar.filing_events, registrar.counsel_verdicts TO %I', :'r_rel')
 WHERE to_regclass('registrar.filing_releases') IS NOT NULL \gexec

-- Hub custody grants: only on a migrated plane=hub database (migration 0032 made the function; the grants are idempotent)
\if :{?role_prefix}
\else
  SELECT 'SELECT registrar.grant_hub_custody()' WHERE to_regprocedure('registrar.grant_hub_custody()') IS NOT NULL \gexec
\endif

\unset QUIET
\if :{?role_prefix}
  \echo 'done: five roles exist and can connect to' :dbname ':' :r_owner :r_app :r_ro :r_rel :r_pred
  -- \echo joins its arguments with spaces, so the full prefix (with its closing underscore) is built in SQL first
  SELECT format('Next: put REGISTRAR_ROLE_PREFIX=%s in db.env (or pass registrar --role-prefix %s), then: registrar migrate; registrar doctor.',
                :'role_prefix' || '_', :'role_prefix' || '_') AS hint \gset
  \echo :hint
  \echo 'The files are ~/FinnDaemon/var/registrar/secrets/db.env (REGISTRAR_OWNER_DSN, REGISTRAR_DSN) and release.env (REGISTRAR_RELEASE_DSN only, mode 600, never in db.env).'
\else
  \echo 'done: seven roles exist and can connect to' :dbname
  \echo 'Next: set REGISTRAR_OWNER_DSN and REGISTRAR_DSN in <home>/secrets/db.env (a Hub also REGISTRAR_FILER_DSN and REGISTRAR_TRACKER_DSN); put REGISTRAR_RELEASE_DSN ONLY in <home>/secrets/release.env (mode 600), never in db.env (see docs/usage.md 4a), then: registrar migrate; registrar doctor'
\endif
