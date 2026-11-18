-- Review fix 2026-11-18: the client cannot choose an identity value. `INSERT ... OVERRIDING SYSTEM VALUE` needs only INSERT, so
-- registrar_app could insert a rules row with version 900001 (the "latest rules row" for ever), or any table's id above the
-- sequence (every "latest row wins" read orders by id). A BEFORE INSERT trigger now refuses a value that is above the
-- sequence's last handed-out value (what the default always satisfies). Run as registrar_owner.
-- SECURITY DEFINER only to read the sequence state (the app role has no privilege on sequences); search_path is pinned and
-- the function touches nothing else.

CREATE FUNCTION registrar.forbid_manual_id() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  seq  regclass;
  last bigint;
  val  bigint;
BEGIN
  seq  := pg_catalog.pg_get_serial_sequence(format('%I.%I', TG_TABLE_SCHEMA, TG_TABLE_NAME), TG_ARGV[0])::regclass;
  val  := (to_jsonb(NEW) ->> TG_ARGV[0])::bigint;
  last := pg_catalog.pg_sequence_last_value(seq);
  IF last IS NULL OR val > last THEN
    RAISE EXCEPTION '%.%.% : the identity value % was not issued by the sequence (identity values are the server''s, not the client''s)',
      TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_ARGV[0], val USING ERRCODE = 'raise_exception';
  END IF;
  RETURN NEW;
END $$;
REVOKE EXECUTE ON FUNCTION registrar.forbid_manual_id() FROM PUBLIC;

DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT c.oid::regclass AS tbl, a.attname
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = 'registrar' AND c.relkind = 'r' AND a.attidentity = 'a' AND NOT a.attisdropped
  LOOP
    EXECUTE format('CREATE TRIGGER no_manual_id BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION registrar.forbid_manual_id(%L)', r.tbl, r.attname);
  END LOOP;
END $$;

-- future registrar tables get the guard through protect()
CREATE OR REPLACE FUNCTION registrar.protect(tbl regclass, stamp boolean DEFAULT true) RETURNS void LANGUAGE plpgsql AS $$
DECLARE idcol name;
BEGIN
  EXECUTE format('CREATE TRIGGER no_update_delete BEFORE UPDATE OR DELETE ON %s FOR EACH ROW EXECUTE FUNCTION registrar.forbid_change()', tbl);
  EXECUTE format('CREATE TRIGGER no_truncate BEFORE TRUNCATE ON %s FOR EACH STATEMENT EXECUTE FUNCTION registrar.forbid_change()', tbl);
  IF stamp THEN
    EXECUTE format('CREATE TRIGGER stamp_ingest_time BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION registrar.set_ingest_time()', tbl);
  END IF;
  SELECT a.attname INTO idcol FROM pg_attribute a WHERE a.attrelid = tbl AND a.attidentity = 'a' AND NOT a.attisdropped LIMIT 1;
  IF idcol IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = tbl AND tgname = 'no_manual_id') THEN
    EXECUTE format('CREATE TRIGGER no_manual_id BEFORE INSERT ON %s FOR EACH ROW EXECUTE FUNCTION registrar.forbid_manual_id(%L)', tbl, idcol);
  END IF;
END $$;
