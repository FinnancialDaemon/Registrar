-- Registrar-Hub hardening (plane=hub only; run as registrar_owner).
-- 1. The reader's views are security barriers: without it a leaky predicate of the reader (a cast error quotes the value) can be
--    evaluated on a submitter row before the view's `visibility = 'public'` filter, and the error text would show it.
-- 2. The owner's numbers (hub_settings: max_filing_lag_sessions, calendar_symbol) are written by the owner only. registrar_app
--    (the ingest and tracking job) reads them and can no longer set its own late-filing limit.
ALTER VIEW registrar.public_idea SET (security_barrier = true);
ALTER VIEW registrar.public_draft SET (security_barrier = true);
ALTER VIEW registrar.public_verdict SET (security_barrier = true);
ALTER VIEW registrar.public_thesis_version SET (security_barrier = true);
ALTER VIEW registrar.public_thesis_event SET (security_barrier = true);
ALTER VIEW registrar.public_outcome SET (security_barrier = true);
ALTER VIEW registrar.public_idea_grade SET (security_barrier = true);
ALTER VIEW registrar.stats_idea_grade SET (security_barrier = true);
REVOKE INSERT ON registrar.hub_settings FROM registrar_app;
