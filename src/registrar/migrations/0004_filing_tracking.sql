-- S4: filing ingest, lineages/versions/verdicts, the shadow tracker (sim orders, tracking, outcomes), rules.
-- Everything here is append-only (privilege AND trigger via registrar.protect, like 0001). Run as registrar_owner.
-- Migration 0003 belongs to another change; nothing here depends on it.
-- Quotes: evidence `quote` fields are outside text and never reach a table; CHECK constraints enforce it.

-- ---- filings: the outbox item log (0001 created the key columns) ------------------------------------------------------
ALTER TABLE registrar.filings
  ADD COLUMN kind              text CHECK (kind IN ('frozen_thesis', 'counsel_verdict', 'lifecycle')),
  ADD COLUMN source_thesis_id  bigint,
  ADD COLUMN row_hash          text CHECK (row_hash ~ '^[0-9a-f]{64}$'),
  ADD COLUMN row_at            timestamptz,
  ADD COLUMN received_at       timestamptz,
  ADD COLUMN status            text NOT NULL DEFAULT 'applied' CHECK (status IN ('applied', 'held')),
  ADD COLUMN reason            text,
  ADD CONSTRAINT filings_payload_quote_free CHECK (NOT jsonb_path_exists(payload, '$.content.evidence[*].quote'));

-- a held row that is applied later is a new event, never an update; current status = latest event, else filings.status
CREATE TABLE registrar.filing_events (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  filing_id   bigint NOT NULL REFERENCES registrar.filings(id),
  at          timestamptz NOT NULL,
  status      text NOT NULL CHECK (status IN ('applied')),
  reason      text,
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---- the user's politics for labelling and costs (new version = new row) -----------------------------------------------
CREATE TABLE registrar.rules (
  version     integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  params      jsonb NOT NULL CHECK (jsonb_typeof(params) = 'object'),
  note        text NOT NULL DEFAULT '',
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---- the thesis: lineage, versions, evidence references, verdicts, lifecycle ------------------------------------------
CREATE TABLE registrar.lineages (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instance_id      text NOT NULL,
  source_thesis_id bigint NOT NULL,
  subject          text NOT NULL,
  origin           text NOT NULL CHECK (origin IN ('analyst', 'user')),
  first_filing_id  bigint NOT NULL REFERENCES registrar.filings(id),
  ingest_time      timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (instance_id, source_thesis_id)
);

CREATE TABLE registrar.thesis_versions (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  lineage_id       bigint NOT NULL REFERENCES registrar.lineages(id),
  version          integer NOT NULL CHECK (version >= 1),
  filing_id        bigint NOT NULL REFERENCES registrar.filings(id),
  frozen_at        timestamptz NOT NULL,
  as_of            timestamptz NOT NULL,
  content_hash     text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  subject          text NOT NULL,
  instrument       text NOT NULL CHECK (instrument IN ('stock', 'etf')),
  direction        text NOT NULL CHECK (direction IN ('long', 'short')),
  benchmark        text NOT NULL,
  horizon_sessions integer NOT NULL,
  success_json     jsonb NOT NULL,
  plan_json        jsonb NOT NULL,
  confidence       text,
  edge_assessment  text CHECK (edge_assessment IN ('supported', 'weak', 'no_edge')),
  trigger_kind     text,
  trigger_ref      text,
  lens_name        text,
  lens_version     text,
  data_quality_json jsonb NOT NULL DEFAULT '[]',
  claim            text,          -- llm_authored text: stored, never scored, never published
  invalidation     text,
  rationale        text,
  risks_json       jsonb,
  content_json     jsonb NOT NULL,  -- the frozen content WITHOUT evidence quotes (hash verified against the original at ingest)
  shadow_track_sent boolean NOT NULL,  -- as sent; false is an anomaly (every version is tracked regardless)
  received_at      timestamptz NOT NULL,
  lag_seconds      integer NOT NULL,
  late_filed       boolean,        -- NULL when no rules row sets max_ingest_lag_hours
  ingest_time      timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (lineage_id, version),
  CONSTRAINT versions_quote_free CHECK (NOT jsonb_path_exists(content_json, '$.evidence[*].quote')),
  CONSTRAINT versions_not_analysis_request CHECK (trigger_kind IS DISTINCT FROM 'analysis_request')
);

CREATE TABLE registrar.evidence (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id     bigint NOT NULL REFERENCES registrar.thesis_versions(id),
  source         text NOT NULL CHECK (source IN ('datafeeder', 'newsfeeder', 'eventhub')),
  ref            text NOT NULL,
  known_at       timestamptz NOT NULL,
  time_estimated boolean NOT NULL DEFAULT false,
  what           text,           -- llm_authored; NO quote column exists
  ingest_time    timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE registrar.counsel_verdicts (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id   bigint NOT NULL REFERENCES registrar.thesis_versions(id),
  filing_id    bigint NOT NULL REFERENCES registrar.filings(id),
  round        integer NOT NULL CHECK (round >= 1),   -- ordinal of the verdict within the lineage by outbox id
  at           timestamptz NOT NULL,
  verdict      text NOT NULL CHECK (verdict IN ('approve', 'require_changes', 'reject')),
  concerns_json jsonb NOT NULL DEFAULT '[]',          -- model_authored
  reasoning    text,                                  -- model_authored
  model        text NOT NULL,
  vendor       text NOT NULL,
  content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE registrar.lifecycle (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  lineage_id       bigint REFERENCES registrar.lineages(id),   -- NULL = unattached (version never frozen, no lineage)
  instance_id      text NOT NULL,
  source_thesis_id bigint NOT NULL,
  version          integer NOT NULL,
  version_filed    boolean NOT NULL,
  content_hash     text NOT NULL,
  from_state       text NOT NULL,
  to_state         text NOT NULL,
  actor_role       text NOT NULL CHECK (actor_role IN ('analyst', 'counsel', 'operator')),
  note             text,
  at               timestamptz NOT NULL,
  filing_id        bigint NOT NULL REFERENCES registrar.filings(id),
  ingest_time      timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---- the shadow tracker ------------------------------------------------------------------------------------------------
-- exactly one simulated order per filed VERSION, created at ingest; its state is derived from tracking rows, never updated
CREATE TABLE registrar.sim_orders (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id  bigint NOT NULL UNIQUE REFERENCES registrar.thesis_versions(id),
  side        text NOT NULL CHECK (side IN ('buy', 'sell')),
  ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- last regular-session close at or before as_of: the reference for pct moves from last_close
CREATE TABLE registrar.plan_refs (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id   bigint NOT NULL REFERENCES registrar.thesis_versions(id),
  price        numeric(18,6) NOT NULL,
  session_date date NOT NULL,
  bars_asof    text NOT NULL,
  computed_at  timestamptz NOT NULL,
  ingest_time  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- one row per (sim order, rule version) result that DIFFERS from the previous one: a rerun on revised or newer bars adds a row
CREATE TABLE registrar.tracking (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  sim_order_id    bigint NOT NULL REFERENCES registrar.sim_orders(id),
  rule_version    integer NOT NULL REFERENCES registrar.rules(version),
  bars_asof       text,
  computed_at     timestamptz NOT NULL,
  adjustment      text NOT NULL,        -- corporate-action policy label, stamped
  status          text NOT NULL CHECK (status IN ('closed', 'open', 'not_triggered', 'pending', 'no_data')),
  label           text NOT NULL CHECK (label IN ('hit', 'miss', 'not_triggered', 'pending', 'no_data')),
  entry_date      date,
  entry_price     numeric(18,6),
  exit_date       date,
  exit_price      numeric(18,6),
  barrier         text,
  trade_ret_pct   numeric(18,6),
  metric_value    numeric(18,6),
  mfe_pct         numeric(18,6),
  mae_pct         numeric(18,6),
  decision_cutoff timestamptz,          -- verdict-before-outcome bound: entry session open, else close of the last entry-window session
  outcome_hash    text NOT NULL CHECK (outcome_hash ~ '^[0-9a-f]{64}$'),   -- over the outcome without bars_asof
  outcome_json    jsonb NOT NULL,       -- the full labelling.Outcome incl. per-session tracking points
  ingest_time     timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- the label of record: written by `registrar label` once a version's label is final (hit, miss, not_triggered, no_data)
CREATE TABLE registrar.outcomes (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  version_id    bigint NOT NULL REFERENCES registrar.thesis_versions(id),
  rule_version  integer NOT NULL REFERENCES registrar.rules(version),
  tracking_id   bigint NOT NULL REFERENCES registrar.tracking(id),
  bars_asof     text,
  adjustment    text NOT NULL,
  labelled_at   timestamptz NOT NULL,
  label         text NOT NULL CHECK (label IN ('hit', 'miss', 'not_triggered', 'no_data')),
  metric_value  numeric(18,6),
  trade_ret_pct numeric(18,6),
  barrier       text,
  mfe_pct       numeric(18,6),
  mae_pct       numeric(18,6),
  outcome_hash  text NOT NULL,
  ingest_time   timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---- guards ------------------------------------------------------------------------------------------------------------
SELECT registrar.protect('registrar.filing_events');
SELECT registrar.protect('registrar.rules');
SELECT registrar.protect('registrar.lineages');
SELECT registrar.protect('registrar.thesis_versions');
SELECT registrar.protect('registrar.evidence');
SELECT registrar.protect('registrar.counsel_verdicts');
SELECT registrar.protect('registrar.lifecycle');
SELECT registrar.protect('registrar.sim_orders');
SELECT registrar.protect('registrar.plan_refs');
SELECT registrar.protect('registrar.tracking');
SELECT registrar.protect('registrar.outcomes');

-- privileges for these tables follow the default privileges set in 0001 (app: INSERT, SELECT; ro and predictor_app: SELECT);
-- the explicit grants/revokes below make the claim independent of that default
REVOKE ALL ON registrar.filing_events, registrar.rules, registrar.lineages, registrar.thesis_versions, registrar.evidence,
  registrar.counsel_verdicts, registrar.lifecycle, registrar.sim_orders, registrar.plan_refs, registrar.tracking,
  registrar.outcomes FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT INSERT, SELECT ON registrar.filing_events, registrar.rules, registrar.lineages, registrar.thesis_versions,
  registrar.evidence, registrar.counsel_verdicts, registrar.lifecycle, registrar.sim_orders, registrar.plan_refs,
  registrar.tracking, registrar.outcomes TO registrar_app;
GRANT SELECT ON registrar.filing_events, registrar.rules, registrar.lineages, registrar.thesis_versions, registrar.evidence,
  registrar.counsel_verdicts, registrar.lifecycle, registrar.sim_orders, registrar.plan_refs, registrar.tracking,
  registrar.outcomes TO registrar_ro, predictor_app;

-- ---- views: derived at read time, nothing stored, nothing rewritten ---------------------------------------------------
-- The thesis is counted ONCE: the representative version of each lineage (registrar.md 6a):
--   approved: highest version with an approve verdict; final_verdict: highest version with any verdict;
--   no_verdict_withdrawn: withdrawn with no verdict at all (last filed version, flagged); else pending_counsel (not counted).
CREATE VIEW registrar.lineage_rep AS
SELECT l.id AS lineage_id, l.origin, l.instance_id, l.source_thesis_id, l.subject,
       COALESCE(a.id, f.id, w.id, p.id) AS version_id,
       CASE WHEN a.id IS NOT NULL THEN 'approved'
            WHEN f.id IS NOT NULL THEN 'final_verdict'
            WHEN w.id IS NOT NULL THEN 'no_verdict_withdrawn'
            ELSE 'pending_counsel' END AS basis,
       (a.id IS NOT NULL OR f.id IS NOT NULL OR w.id IS NOT NULL) AS counted
FROM registrar.lineages l
LEFT JOIN LATERAL (SELECT v.id FROM registrar.thesis_versions v
                   WHERE v.lineage_id = l.id AND EXISTS (SELECT 1 FROM registrar.counsel_verdicts c WHERE c.version_id = v.id AND c.verdict = 'approve')
                   ORDER BY v.version DESC LIMIT 1) a ON true
LEFT JOIN LATERAL (SELECT v.id FROM registrar.thesis_versions v
                   WHERE v.lineage_id = l.id AND EXISTS (SELECT 1 FROM registrar.counsel_verdicts c WHERE c.version_id = v.id)
                   ORDER BY v.version DESC LIMIT 1) f ON true
LEFT JOIN LATERAL (SELECT v.id FROM registrar.thesis_versions v
                   WHERE v.lineage_id = l.id AND EXISTS (SELECT 1 FROM registrar.lifecycle y WHERE y.lineage_id = l.id AND y.to_state = 'withdrawn' AND y.version_filed)
                   ORDER BY v.version DESC LIMIT 1) w ON true
LEFT JOIN LATERAL (SELECT v.id FROM registrar.thesis_versions v WHERE v.lineage_id = l.id ORDER BY v.version DESC LIMIT 1) p ON true;

CREATE VIEW registrar.current_tracking AS
SELECT DISTINCT ON (sim_order_id, rule_version) * FROM registrar.tracking ORDER BY sim_order_id, rule_version, id DESC;

CREATE VIEW registrar.current_outcomes AS
SELECT DISTINCT ON (version_id, rule_version) * FROM registrar.outcomes ORDER BY version_id, rule_version, id DESC;

-- headline rows: one outcome per counted lineage (the representative version), origin included
CREATE VIEW registrar.counted_outcomes AS
SELECT r.lineage_id, r.origin, r.basis, o.version_id, o.rule_version, o.label, o.metric_value, o.trade_ret_pct, o.barrier,
       o.mfe_pct, o.mae_pct, o.adjustment, o.bars_asof, o.labelled_at
FROM registrar.lineage_rep r JOIN registrar.current_outcomes o ON o.version_id = r.version_id
WHERE r.counted;

-- verdict-before-outcome (G1): true only if the verdict is later than the freeze and earlier than the decision cutoff
-- (entry session open, or the end of the entry window when never triggered); NULL while the cutoff is unknown
CREATE VIEW registrar.verdict_timing AS
SELECT c.id AS verdict_id, c.version_id, t.rule_version, t.decision_cutoff,
       CASE WHEN t.decision_cutoff IS NULL THEN NULL
            ELSE (c.at > v.frozen_at AND c.at < t.decision_cutoff) END AS before_outcome
FROM registrar.counsel_verdicts c
JOIN registrar.thesis_versions v ON v.id = c.version_id
JOIN registrar.sim_orders s ON s.version_id = v.id
JOIN registrar.current_tracking t ON t.sim_order_id = s.id;

REVOKE ALL ON registrar.lineage_rep, registrar.current_tracking, registrar.current_outcomes, registrar.counted_outcomes,
  registrar.verdict_timing FROM PUBLIC, registrar_app, registrar_ro, predictor_app;
GRANT SELECT ON registrar.lineage_rep, registrar.current_tracking, registrar.current_outcomes, registrar.counted_outcomes,
  registrar.verdict_timing TO registrar_app, registrar_ro, predictor_app;
