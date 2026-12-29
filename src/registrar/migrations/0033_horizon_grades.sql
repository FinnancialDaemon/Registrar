-- D85: idea_grade stores one row per horizon window, including the
-- DAY/SHORT class (1/2/3 sessions). Replaces the 0028 CHECK.
-- NOTE: do NOT call registrar.protect here — 0028 (line 114) already
-- installed the append-only triggers on registrar.idea_grade.
DO $$
DECLARE c text;
BEGIN
  FOR c IN SELECT conname FROM pg_constraint
           WHERE conrelid = 'registrar.idea_grade'::regclass
             AND pg_get_constraintdef(oid) LIKE '%5_sessions%'
  LOOP EXECUTE format('ALTER TABLE registrar.idea_grade DROP CONSTRAINT %I', c);
  END LOOP;
END $$;
ALTER TABLE registrar.idea_grade ADD CONSTRAINT idea_grade_horizon_check
  CHECK (horizon IN ('1_sessions', '2_sessions', '3_sessions',
                     '5_sessions', '10_sessions', '15_sessions'));
