-- Registrar-Hub (S13) record, plane=hub ONLY (`registrar migrate --plane hub`; never created under plane=registrar). Proposed DDL of
-- docs/server/registrar-hub.md section 4 plus the columns noted there. Append-only (privilege AND trigger via registrar.protect).
-- Table names are singular here; the v1.4 plural tables (thesis_versions, counsel_verdicts, outcomes, lineages) are a different
-- thing and stay untouched (unused under plane=hub). The outbox table is NOT created yet (build step g). Run as registrar_owner.

CREATE TABLE registrar.idea (
  idea_id       text PRIMARY KEY,
  origin        text NOT NULL CHECK (origin IN ('system', 'user')),     -- v1.4 lineages.origin (analyst|user|earnings_filter) is untouched
  symbol        text NOT NULL CHECK (symbol ~ '^[A-Z][A-Z0-9.\-]{0,9}$'),
  benchmark     text NOT NULL CHECK (benchmark ~ '^[A-Z][A-Z0-9.\-]{0,9}$'),
  plan_date     date NOT NULL,
  bars_as_of    timestamptz NOT NULL,
  received_at   timestamptz NOT NULL,                                   -- stamped at ingest
  visibility    text NOT NULL CHECK (visibility IN ('public', 'submitter')),
  bundle_sha256 text NOT NULL UNIQUE CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT idea_system_is_public CHECK (origin <> 'system' OR visibility = 'public')
);
CREATE TABLE registrar.draft (
  draft_id    text PRIMARY KEY,
  idea_id     text NOT NULL REFERENCES registrar.idea,
  n           integer NOT NULL CHECK (n >= 1),
  body        jsonb NOT NULL,      -- model_authored: stored, never scored
  validator   jsonb NOT NULL,
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (idea_id, n)
);
CREATE TABLE registrar.verdict (
  verdict_id  text PRIMARY KEY,
  draft_id    text NOT NULL REFERENCES registrar.draft,
  round       integer NOT NULL CHECK (round >= 1),
  verdict     text NOT NULL CHECK (verdict IN ('approve', 'require_changes', 'reject')),
  concerns    jsonb NOT NULL DEFAULT '[]',   -- model_authored
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (draft_id, round)
);
CREATE TABLE registrar.thesis_version (
  thesis_id   text NOT NULL,
  version     integer NOT NULL CHECK (version = 1),   -- one filed thesis version per candidate bundle (revisions are drafts)
  idea_id     text NOT NULL UNIQUE REFERENCES registrar.idea,
  draft_id    text NOT NULL REFERENCES registrar.draft,
  plan        jsonb NOT NULL,
  derived     jsonb NOT NULL,
  snapshot    jsonb NOT NULL,
  evidence    jsonb NOT NULL,      -- references only: [{"ref": URL}]; no quote and no note (see registrar-hub.md section 5)
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (thesis_id, version),
  CONSTRAINT evidence_refs_only CHECK (jsonb_typeof(evidence) = 'array'
    AND NOT jsonb_path_exists(evidence, '$[*].quote') AND NOT jsonb_path_exists(evidence, '$[*].note'))
);
CREATE TABLE registrar.thesis_event (
  event_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  thesis_id   text NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('filed', 'published', 'entry_triggered', 'tp_hit', 'sl_hit', 'time_stop', 'expired_unfilled')),
  at          timestamptz NOT NULL,
  detail      jsonb NOT NULL DEFAULT '{}',
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (thesis_id, kind)
);
CREATE TABLE registrar.outcome (
  thesis_id           text NOT NULL,
  as_of               date NOT NULL,
  rule_version        text NOT NULL,
  status              text NOT NULL CHECK (status IN ('closed', 'expired_unfilled')),
  realized_return_pct numeric(18,6),
  r_multiple          numeric(18,6),
  mfe_pct             numeric(18,6),
  mae_pct             numeric(18,6),
  excess_pct          numeric(18,6),
  "window"            jsonb NOT NULL,
  ingest_time         timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (thesis_id, as_of)
);
CREATE TABLE registrar.idea_grade (
  idea_id              text NOT NULL REFERENCES registrar.idea,
  horizon              text NOT NULL CHECK (horizon IN ('5_sessions', '10_sessions', '15_sessions')),
  rule_version         text NOT NULL,
  excess_pct           numeric(18,6) NOT NULL,
  symbol_return_pct    numeric(18,6) NOT NULL,
  benchmark_return_pct numeric(18,6) NOT NULL,
  as_of                date NOT NULL,
  ingest_time          timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (idea_id, horizon)
);
CREATE TABLE registrar.rejection (            -- late-filing, envelope and schema rejections, append-only
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  bundle_sha256 text NOT NULL CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
  at            timestamptz NOT NULL,
  reason        text NOT NULL,
  detail        jsonb NOT NULL DEFAULT '{}',
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE registrar.gate_snapshot (        -- written by the gate job (build step e); created now
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  horizon     text NOT NULL,
  at          timestamptz NOT NULL,
  state       text NOT NULL,
  report      jsonb NOT NULL,
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE registrar.hub_settings (         -- the owner's numbers: no default; the latest row of a key is in force; unset = no row
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  key         text NOT NULL CHECK (key IN ('max_filing_lag_sessions', 'calendar_symbol')),
  value       text NOT NULL CHECK (length(value) BETWEEN 1 AND 20),
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

SELECT registrar.protect('registrar.idea');
SELECT registrar.protect('registrar.draft');
SELECT registrar.protect('registrar.verdict');
SELECT registrar.protect('registrar.thesis_version');
SELECT registrar.protect('registrar.thesis_event');
SELECT registrar.protect('registrar.outcome');
SELECT registrar.protect('registrar.idea_grade');
SELECT registrar.protect('registrar.rejection');
SELECT registrar.protect('registrar.gate_snapshot');
SELECT registrar.protect('registrar.hub_settings');

-- The reader sees public rows only, through views (owner-privileged views: the reader holds no right on the base tables).
CREATE VIEW registrar.public_idea AS
  SELECT idea_id, origin, symbol, benchmark, plan_date, bars_as_of, received_at FROM registrar.idea WHERE visibility = 'public';
CREATE VIEW registrar.public_draft AS
  SELECT d.draft_id, d.idea_id, d.n, d.body, d.validator FROM registrar.draft d JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
CREATE VIEW registrar.public_verdict AS
  SELECT v.verdict_id, v.draft_id, v.round, v.verdict, v.concerns FROM registrar.verdict v
  JOIN registrar.draft d USING (draft_id) JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
CREATE VIEW registrar.public_thesis_version AS
  SELECT t.thesis_id, t.version, t.idea_id, t.draft_id, t.plan, t.derived, t.snapshot, t.evidence
  FROM registrar.thesis_version t JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
CREATE VIEW registrar.public_thesis_event AS
  SELECT e.event_id, e.thesis_id, e.kind, e.at, e.detail FROM registrar.thesis_event e
  JOIN registrar.thesis_version t USING (thesis_id) JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
CREATE VIEW registrar.public_outcome AS
  SELECT o.* FROM registrar.outcome o JOIN registrar.thesis_version t USING (thesis_id) JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
CREATE VIEW registrar.public_idea_grade AS
  SELECT g.* FROM registrar.idea_grade g JOIN registrar.idea i USING (idea_id) WHERE i.visibility = 'public';
-- aggregate statistics may use submitter rows, never with a ticker or an id
CREATE VIEW registrar.stats_idea_grade AS
  SELECT i.origin, i.visibility, g.horizon, g.excess_pct, g.as_of FROM registrar.idea_grade g JOIN registrar.idea i USING (idea_id);

REVOKE ALL ON registrar.idea, registrar.draft, registrar.verdict, registrar.thesis_version, registrar.thesis_event, registrar.outcome,
  registrar.idea_grade, registrar.rejection, registrar.gate_snapshot, registrar.hub_settings
  FROM PUBLIC, registrar_ro, predictor_app;
REVOKE ALL ON registrar.public_idea, registrar.public_draft, registrar.public_verdict, registrar.public_thesis_version,
  registrar.public_thesis_event, registrar.public_outcome, registrar.public_idea_grade, registrar.stats_idea_grade FROM PUBLIC, registrar_app, predictor_app;
GRANT SELECT ON registrar.public_idea, registrar.public_draft, registrar.public_verdict, registrar.public_thesis_version,
  registrar.public_thesis_event, registrar.public_outcome, registrar.public_idea_grade, registrar.stats_idea_grade TO registrar_ro;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON registrar.public_idea, registrar.public_draft, registrar.public_verdict, registrar.public_thesis_version,
  registrar.public_thesis_event, registrar.public_outcome, registrar.public_idea_grade, registrar.stats_idea_grade FROM registrar_ro;
GRANT INSERT, SELECT ON registrar.idea, registrar.draft, registrar.verdict, registrar.thesis_version, registrar.thesis_event, registrar.outcome,
  registrar.idea_grade, registrar.rejection, registrar.gate_snapshot, registrar.hub_settings TO registrar_app;
