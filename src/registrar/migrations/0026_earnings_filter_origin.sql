-- A third thesis origin, `earnings_filter`: a pick of the earnings filter that the user sent for review, graded apart from `user` and
-- `analyst` (user decision 2026-11-27). Run as registrar_owner. Only the CHECK on lineages.origin is replaced, by a wider one: every
-- existing row satisfies it and none is edited, rewritten or backfilled. The views read origin as it is, so none changes. No role,
-- grant or trigger is touched.
ALTER TABLE registrar.lineages DROP CONSTRAINT lineages_origin_check;
ALTER TABLE registrar.lineages ADD CONSTRAINT lineages_origin_check CHECK (origin IN ('analyst', 'user', 'earnings_filter'));
