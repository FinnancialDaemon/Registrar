-- predictor schema only: the sealed holdout is opened once per (predictor_id, version, code_hash, params_hash),
-- not per version string. Any code or params change is a new predictor with its own window.
-- Rows written under the old version-keyed scheme keep NULL hashes: they stay in the log (append-only) but open nothing.
ALTER TABLE predictor.holdout_log ADD COLUMN code_hash text, ADD COLUMN params_hash text;
ALTER TABLE predictor.holdout_log DROP CONSTRAINT holdout_log_predictor_id_version_key;
ALTER TABLE predictor.holdout_log ADD CONSTRAINT holdout_log_hashes_together CHECK ((code_hash IS NULL) = (params_hash IS NULL));
CREATE UNIQUE INDEX holdout_log_once_per_hash ON predictor.holdout_log (predictor_id, version, code_hash, params_hash);
