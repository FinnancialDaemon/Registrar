-- Registrar-Hub (plane=hub only; run as registrar_owner): the gate and statistics need more of the owner's numbers, and the read API (registrar_ro)
-- needs to see them and the gate snapshots without any right on the base tables.
-- 1. hub_settings accepts the gate / statistics keys (no default for any of them: unset = the code refuses and names the key).
ALTER TABLE registrar.hub_settings DROP CONSTRAINT hub_settings_key_check;
ALTER TABLE registrar.hub_settings ADD CONSTRAINT hub_settings_key_check CHECK (key IN (
  'max_filing_lag_sessions', 'calendar_symbol', 'min_sample_size', 'confidence_level', 'bootstrap_seed', 'bootstrap_resamples',
  'gate_min_closed_filled', 'gate_min_span_days', 'gate_min_mean_excess_pct'));
-- 2. security-barrier views for the reader: the latest value of each owner number, and the gate snapshots (built from published
--    theses only; no ticker, no submitter row can be in them).
CREATE VIEW registrar.reader_settings AS
  SELECT DISTINCT ON (key) key, value FROM registrar.hub_settings ORDER BY key, id DESC;
CREATE VIEW registrar.public_gate_snapshot AS
  SELECT id, horizon, at, state, report FROM registrar.gate_snapshot;
ALTER VIEW registrar.reader_settings SET (security_barrier = true);
ALTER VIEW registrar.public_gate_snapshot SET (security_barrier = true);
REVOKE ALL ON registrar.reader_settings, registrar.public_gate_snapshot FROM PUBLIC, registrar_app, predictor_app;
GRANT SELECT ON registrar.reader_settings, registrar.public_gate_snapshot TO registrar_ro;
