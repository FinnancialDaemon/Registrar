-- Registrar: DBA script that creates the four PostgreSQL roles and the database. Idempotent.
--
-- Run as a superuser, from the shell (set_password prompts for each role's password, hidden, sent already hashed):
--
--   sudo -u postgres psql -X -d postgres -v dbname=registrar -v set_password=1 -f scripts/create_pg_role.sql
--
-- Variables (psql -v NAME=VALUE):
--   dbname          required  database the Registrar uses (created, owned by registrar_owner, if missing)
--   skip_create_db  optional  any value: do not create the database (it must exist)
--   set_password    optional  any value: prompt for the password of each of the four roles. Passwords are never in
--                             a variable, a file or the command line; this script contains none.
--   connlimit       optional  CONNECTION LIMIT per role (default 20)
--
-- Roles (plan_postgres_predictor_eval.md section 2). None is superuser, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS.
--   registrar_owner  owns the database and both schemas; runs migrations (`registrar migrate`); no daemon uses it
--   registrar_app    INSERT and SELECT on schema registrar (append-only); the grants are made by the migration
--   registrar_ro     SELECT on both schemas (reports, MCP)
--   predictor_app    full rights on schema predictor only; SELECT on registrar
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

SELECT format('CREATE ROLE %I', r) FROM unnest(ARRAY['registrar_owner','registrar_app','registrar_ro','predictor_app']) r
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) \gexec
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT %s',
              r, (:'connlimit')::int)
  FROM unnest(ARRAY['registrar_owner','registrar_app','registrar_ro','predictor_app']) r \gexec

\if :{?skip_create_db}
\else
  SELECT format('CREATE DATABASE %I OWNER registrar_owner', :'dbname')
   WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname') \gexec
\endif
SELECT format('ALTER DATABASE %I OWNER TO registrar_owner', :'dbname') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'dbname') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO registrar_owner, registrar_app, registrar_ro, predictor_app', :'dbname') \gexec

\if :{?set_password}
  \password registrar_owner
  \password registrar_app
  \password registrar_ro
  \password predictor_app
\endif

\unset QUIET
\echo 'done: four roles exist and can connect to' :dbname
\echo 'Next: set REGISTRAR_OWNER_DSN and REGISTRAR_DSN (see README), then: registrar migrate; registrar doctor'
