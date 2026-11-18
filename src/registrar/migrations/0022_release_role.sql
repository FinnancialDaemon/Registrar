-- The release barrier moves into the DATABASE: only the role registrar_release may insert into registrar.filing_releases and
-- registrar.filing_events (the two writes that apply a held Counsel verdict). registrar_app, which the filing path uses, loses both,
-- so a bug or an agent in that path cannot release a held verdict. Run as registrar_owner.
-- The role is created by scripts/create_pg_role.sql (idempotent, no password here). If it does not exist yet this migration only
-- revokes from registrar_app; the script grants to the role later (it re-applies the same grants), in either order.
REVOKE INSERT ON registrar.filing_releases, registrar.filing_events FROM registrar_app;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'registrar_release') THEN
    GRANT USAGE ON SCHEMA registrar TO registrar_release;
    GRANT SELECT ON registrar.filings, registrar.filing_events, registrar.filing_releases, registrar.thesis_versions,
                    registrar.lineages, registrar.counsel_verdicts TO registrar_release;
    GRANT INSERT ON registrar.filing_releases, registrar.filing_events, registrar.counsel_verdicts TO registrar_release;
  ELSE
    RAISE NOTICE 'role registrar_release does not exist yet: run scripts/create_pg_role.sql, then `registrar doctor`';
  END IF;
END $$;
