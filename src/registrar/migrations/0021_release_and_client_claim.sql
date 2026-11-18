-- (1) A held Counsel verdict stays held until a HUMAN releases it: an append-only record of who, when and why.
--     Nothing in the filing path reads or writes this table to apply a verdict by itself; `registrar gate release` does.
-- (2) received_at was stamped by the INGESTING PROCESS's clock (clock.now()), not by the server. It is renamed to say what it is:
--     an unverified client claim. Only the server-stamped ingest_time may serve a point-in-time cut, a grade or an ordering.
-- Run as registrar_owner.

ALTER TABLE registrar.thesis_versions RENAME COLUMN received_at TO client_received_at;
ALTER TABLE registrar.filings         RENAME COLUMN received_at TO client_received_at;
COMMENT ON COLUMN registrar.thesis_versions.client_received_at IS 'UNVERIFIED CLIENT CLAIM (the ingesting process''s clock). Audit only: never used for a cut, a grade or an ordering; use ingest_time (server).';
COMMENT ON COLUMN registrar.filings.client_received_at         IS 'UNVERIFIED CLIENT CLAIM (the ingesting process''s clock). Audit only: never used for a cut, a grade or an ordering; use ingest_time (server).';

CREATE TABLE registrar.filing_releases (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  filing_id   bigint NOT NULL UNIQUE REFERENCES registrar.filings(id),
  released_by text NOT NULL CHECK (length(btrim(released_by)) > 0),   -- who: the human's name, as he states it
  os_user     text,                                                   -- the operating-system user that ran the command (audit)
  reason      text NOT NULL CHECK (length(btrim(reason)) > 0),        -- why: required
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()          -- when: the server's clock
);

-- only a held counsel_verdict filing can be released
CREATE FUNCTION registrar.check_releasable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM registrar.filings f WHERE f.id = NEW.filing_id AND f.kind = 'counsel_verdict' AND f.status = 'held') THEN
    RAISE EXCEPTION 'filing % is not a held counsel_verdict: nothing to release', NEW.filing_id USING ERRCODE = 'raise_exception';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER only_held_verdicts BEFORE INSERT ON registrar.filing_releases FOR EACH ROW EXECUTE FUNCTION registrar.check_releasable();

SELECT registrar.protect('registrar.filing_releases');
REVOKE ALL ON registrar.filing_releases FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.filing_releases TO registrar_app;
GRANT SELECT ON registrar.filing_releases TO registrar_ro, predictor_app;
