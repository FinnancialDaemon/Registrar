-- Registrar-Hub transactional outbox (plane=hub only; registrar-hub.md sections 4 and 8, IF-S27). Run as registrar_owner.
-- `outbox` holds the facts EventHub will receive (the five fact fields; event_time is when the thing happened); ingest and track insert a row
-- IN THE SAME TRANSACTION as the thesis event it announces, so an event exists if and only if its row does. (kind, ref) is unique: a fact
-- is queued once. The table is append-only for every role, so "published" is not a column that is updated: `outbox_done` appends one row
-- per outbox row the relay finished (delivered, or refused for good by EventHub). Pending = no outbox_done row.
CREATE TABLE registrar.outbox (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind        text NOT NULL CHECK (kind IN ('thesis_published', 'thesis_updated')),
  subject     text NOT NULL CHECK (subject ~ '^[A-Za-z0-9][A-Za-z0-9._=^/:-]{0,63}$'),
  ref         text NOT NULL CHECK (length(ref) BETWEEN 1 AND 512),
  event_time  timestamptz NOT NULL,
  payload     jsonb NOT NULL,
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (kind, ref)
);
CREATE TABLE registrar.outbox_done (
  outbox_id   bigint PRIMARY KEY REFERENCES registrar.outbox,
  outcome     text NOT NULL CHECK (outcome IN ('delivered', 'rejected')),
  detail      text NOT NULL DEFAULT '' CHECK (length(detail) <= 100),
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);
SELECT registrar.protect('registrar.outbox');
SELECT registrar.protect('registrar.outbox_done');
REVOKE ALL ON registrar.outbox, registrar.outbox_done FROM PUBLIC, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.outbox, registrar.outbox_done TO registrar_app;
