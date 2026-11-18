-- Review 2026-11-18. Run as registrar_owner. Append-only: nothing existing is edited or deleted.
-- (1) A Counsel verdict row can be inserted only for a filing that (a) is a counsel_verdict filing, (b) belongs to the thesis of the
--     version it is attached to, and (c) is not held, or is held AND has a registrar.filing_releases row. Until now the grants were
--     the only barrier: registrar_app (and registrar_release) could INSERT into counsel_verdicts for a held filing, and
--     lineage_rep / counted_outcomes read counsel_verdicts directly.
--     The legitimate writers keep working: the ingest path inserts the filing as 'applied' and then the verdict; `gate release`
--     inserts the filing_releases row first and then the verdict.
-- (2) One verdict per filing and one round per version (unique indexes). Assumption: the real database holds no duplicates (a
--     duplicate could only come from the bug this migration closes). The migration cannot fail on existing rows: if a duplicate
--     exists, the index is NOT created, a WARNING is raised and `registrar doctor` reports FAIL "verdict guard" until it is fixed
--     by a person (append-only: a correction is a new row, never an edit). `round` is now the ordinal of the verdict within its VERSION
--     (max + 1); rows written earlier carry the old per-lineage ordinal, which is also unique within a version.
-- (3) verdict_timing (the verdict-before-outcome check) no longer trusts the client-supplied `at` alone: the SERVER's ingest_time of
--     the verdict (and of its release, whichever is later) must also be earlier than the decision cutoff.

CREATE FUNCTION registrar.check_verdict_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  f record;
  l record;
BEGIN
  SELECT id, kind, status, instance_id, source_thesis_id INTO f FROM registrar.filings WHERE id = NEW.filing_id;
  IF NOT FOUND OR f.kind IS DISTINCT FROM 'counsel_verdict' THEN
    RAISE EXCEPTION 'filing % is not a counsel_verdict filing: no verdict can hang from it', NEW.filing_id USING ERRCODE = 'raise_exception';
  END IF;
  SELECT li.instance_id, li.source_thesis_id INTO l
    FROM registrar.thesis_versions v JOIN registrar.lineages li ON li.id = v.lineage_id WHERE v.id = NEW.version_id;
  IF NOT FOUND OR l.instance_id IS DISTINCT FROM f.instance_id OR l.source_thesis_id IS DISTINCT FROM f.source_thesis_id THEN
    RAISE EXCEPTION 'filing % does not belong to the thesis of version %', NEW.filing_id, NEW.version_id USING ERRCODE = 'raise_exception';
  END IF;
  IF f.status = 'held' AND NOT EXISTS (SELECT 1 FROM registrar.filing_releases r WHERE r.filing_id = f.id) THEN
    RAISE EXCEPTION 'filing % is held and has no release: only `registrar gate release` (a logged human action) applies it', NEW.filing_id
      USING ERRCODE = 'raise_exception';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER verdict_needs_applied_filing BEFORE INSERT ON registrar.counsel_verdicts FOR EACH ROW EXECUTE FUNCTION registrar.check_verdict_insert();

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM registrar.counsel_verdicts GROUP BY filing_id HAVING count(*) > 1) THEN
    RAISE WARNING 'counsel_verdicts has several verdicts for one filing: unique index counsel_verdicts_one_per_filing NOT created; doctor FAILs until fixed by a person';
  ELSE
    CREATE UNIQUE INDEX counsel_verdicts_one_per_filing ON registrar.counsel_verdicts (filing_id);
  END IF;
  IF EXISTS (SELECT 1 FROM registrar.counsel_verdicts GROUP BY version_id, round HAVING count(*) > 1) THEN
    RAISE WARNING 'counsel_verdicts has a repeated (version, round): unique index counsel_verdicts_one_round_per_version NOT created; doctor FAILs until fixed by a person';
  ELSE
    CREATE UNIQUE INDEX counsel_verdicts_one_round_per_version ON registrar.counsel_verdicts (version_id, round);
  END IF;
END $$;
COMMENT ON COLUMN registrar.counsel_verdicts.round IS 'ordinal of the verdict within its version (max + 1 at insert; rows before migration 0023 carry the per-lineage ordinal)';

CREATE OR REPLACE VIEW registrar.verdict_timing AS
SELECT c.id AS verdict_id, c.version_id, t.rule_version, t.decision_cutoff,
       CASE WHEN t.decision_cutoff IS NULL THEN NULL
            ELSE (c.at > v.frozen_at AND c.at < t.decision_cutoff
                  AND GREATEST(c.ingest_time, rel.ingest_time) < t.decision_cutoff) END AS before_outcome   -- GREATEST skips a NULL (no release)
FROM registrar.counsel_verdicts c
JOIN registrar.thesis_versions v ON v.id = c.version_id
LEFT JOIN registrar.filing_releases rel ON rel.filing_id = c.filing_id
JOIN registrar.sim_orders s ON s.version_id = v.id
JOIN registrar.current_tracking t ON t.sim_order_id = s.id;
