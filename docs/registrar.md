# Registrar: design (rewritten 2026-11-10; scope corrected, then reconciled with the built Analysts the same day)

**Amended 2026-11-17: read `plan_postgres_predictor_eval.md` too.** PostgreSQL replaces SQLite (sections 2 and 5), the Predictor joins this repo as a second package, section 11 is superseded by that page's section 9, decisions D14-D18 are there.

Status: **design only, nothing built.** Scope corrected by the user on 2026-11-10 (section 12): FinnancialDaemon is a **prediction and analysis system for stocks**.
The user executes real orders BY HAND at the broker; the Registrar only REGISTERS what the user reports. No automated trading exists yet; integration comes only once the system is mature.
The filing format (section 3a) was reconciled the same day with the **built** Analysts side (`~/FinnancialDaemon/Analysts`: `docs/analyst.md`, `src/analysts/store.py`, `thesis.py`, `cli.py`, read, not run). Where the two designs differed, this doc adapted to Analysts (section 14 lists every mismatch).
Origin: the "thesis journal" idea of `~/agentic_trading/summaries/2026-11-08_analyst_predictions_planning.md`; the shadow tracker of
`~/agentic_trading/summaries/2026-11-05_prediction_priority.md` (step 4) moved here on 2026-11-09.
"Registrar" was chosen over TrackRecord, Logbook, Scorekeeper, Chronicle and Docket: it records and certifies, never alters, and decides nothing.
If this doc and the code disagree, the code wins and the doc gets fixed.

## 1. Purpose

Keep one permanent, honest record of what was thought and what was done, and grade the thinking later. It records:
- **Theses with their plan and Counsel's verdicts**, frozen at filing, with the evidence references available at that moment. A thesis is a **lineage** of one or more filed **versions** (section 3a).
- **(a) SIMULATED orders (shadow):** every filed version is tracked automatically as a paper trade, whatever Counsel or the user decide.
- **(b) REAL orders, as the user reports them:** placed, filled, partial, cancelled, not executed, expired; with fill price, quantity, time, fees, deviations from the plan and exit reason.
- **(c) The comparison, per thesis, of (a) and (b):** did the user's execution help or hurt.

Over months this answers: which signals have predictive value; how good the Analyst is against a benchmark; **whether the user's own ideas, the Analyst's and the earnings-filter picks the user sends for review do better or worse than each other (by origin)**; how good Counsel's verdicts are;
how the user's execution compares with the plan; and what a model can learn (training set for the user's simulation idea).

**Not filed, not graded:** `analysis_request` outputs. They are saved as reports in `analysts.db` (`analysts report save`), are never theses, never enter the outbox and never reach the Registrar. The Registrar refuses a filed thesis whose `trigger.kind` is `analysis_request` (defence in depth) and has no table for reports.

## 2. What it is, and what it is not

- **A script/CLI plus a library and a SQLite database, cron-friendly.** A read-only REST layer with tokens comes later (section 9). No port until then.
- **Not an agent.** No LLM in the storing, simulating or labelling path. The same prices and the same rule version always give the same result.
- **Append-only.** Theses, plans, verdicts, evidence, filings, decisions, simulated and real order rows are never edited or deleted; a correction is a new row that refers to the old one (void-by-append).
- **Point-in-time.** Evidence holds only what was known when the thesis was frozen (`known_at <= as_of <= frozen_at`, checked at filing); simulation and labelling read prices `asof` the moment they are computed and store that moment.
- **It places no orders and decides nothing.** "Real order" means a record of what the user did by hand and reported. There is no route to any broker or engine.
- **It is the permanent record.** `analysts.db` (the Analyst's store) is a working copy; frozen versions, Counsel's verdicts and lifecycle moves are copied here from its outbox (section 3a). The Registrar **never opens `analysts.db`**; it reads bundle files only.
- **Pruning is manual only.** The Registrar has no prune command, no retention job and no automatic deletion of anything (database rows or archived bundle files). If the user ever prunes, it is by hand, outside the tool, after a backup. The Analysts working copy is likewise pruned by the user by hand, only after receipts exist for the rows concerned; nothing is deleted automatically on either side.
- **Mechanism vs politics.** Windows, slippage, barrier defaults, sample-size thresholds and the late-filing limit are the user's choices stored in the database (`rules`); shipped values are labelled "example, not a recommendation". The success rule of a thesis is part of the thesis (the Analyst writes it, Counsel judges it); the Registrar only applies it.
- **Future, nothing built:** importing fills from a trading ledger returns only when automated execution arrives. Nothing here prepares for it beyond keeping real fills in their own tables.

## 3. The flow and who may do what

```
Analyst (LLM, read-only)  writes thesis + plan (drafts live in analysts.db; origin analyst|user|earnings_filter)
   --> request-counsel: version FROZEN, hash H, queued in the Analysts outbox (frozen_thesis row)
   --> Counsel (other vendor, max 2 revision rounds, holds the veto): approve | reject | require_changes   (verdict row queued, bound to version and hash)
   --> lifecycle moves queued (submitted_to_counsel, approved_by_counsel | disputed, shelved, withdrawn, presented_to_user, user_accepted | user_declined, expired)
   --> FILING: `analysts filing pending` writes the bundle; `registrar filing ingest` reads it   ==> a shadow simulated order opens for EVERY filed version
   --> Operator suggests the plan to the USER (a message, not a write)
   --> USER decides and executes BY HAND at the broker
   --> USER reports what happened: via the Operator (audited command, user approves) or the Registrar CLI directly
```
1. **Analyst** writes a thesis and a plan (section 5, `plan`) as a draft in `analysts.db`. It reads the Registrar read path but never writes to it. A revision is a new **version** of the same thesis (a lineage), never a new thesis.
2. **Counsel** approves, rejects or requires changes, and **holds the veto**. Its verdict is bound to a frozen version and hash and time-stamped. Counsel is graded: a verdict counts as "before the outcome" only if its `at` precedes the simulated entry of that version (checked by timestamps, section 10 G1).
3. **Filing** is mechanical: the Analysts outbox rows are written to a bundle file by `analysts filing pending` and read by `registrar filing ingest` (section 3a). Rejected, disputed, shelved and withdrawn theses are filed too (every frozen version is). Drafts that were never frozen are never filed.
4. **Operator** suggests approved plans to the user. It does not submit orders.
5. **User decides** and trades by hand. The Operator records `user_accepted` / `user_declined` on the Analysts side (a lifecycle row, filed). `registrar decide` is the user's own stance in the Registrar (section 5, `decisions`); it gates nothing.
6. **User reports** each real step (section 4, section 8). Every real order links to a thesis by an explicit `--thesis` reference given by the user (no automatic matching).

## 3a. The filing format: Analysts outbox to Registrar (reconciled 2026-11-10)

**Producer (built, Analysts).** Every freeze, verdict and lifecycle move from the freeze on is queued automatically in table `outbox` of `analysts.db` (id, thesis_id, kind, payload, at) by the store itself; no agent chooses what is queued.
`analysts filing pending` prints the rows that have no receipt as one JSON object on stdout, keys sorted: `{"envelope": {...}, "pending": [ROW, ...]}`, rows ordered by `id` ascending. A **bundle file** is that output saved to a file (`analysts filing pending > bundle.json`). It is the only thing the Registrar reads from the Analysts side.
Receipts go back by `analysts filing confirm FILING_ID --registrar-ref REF` (one per row) or all at once by `analysts filing confirm --receipts-file FILE` (the Registrar's receipts file; its `source` must equal the instance id; all receipts are recorded or none). `REF` must be `rg1:<instance_id>:<FILING_ID>:<12 hex>`, at most 100 characters, no control characters; Analysts refuses a ref whose instance id is another database's, whose id differs from FILING_ID, for a row that does not exist or already has a receipt, or that is not in `rg1:` form. A row can be confirmed once.

**ENVELOPE** (key `envelope`, built; names are Analysts' and final):

| Field | Rule |
|---|---|
| `format` | exactly `analysts-outbox/1`; any other value (a newer or unknown version) refuses the whole bundle |
| `instance_id` | `an-` + 32 lower-case hex; random, made once when `analysts.db` is created, kept in its append-only `meta` table; a recreated database gets a new one. **The Registrar's source key** |
| `generated_at` | UTC time of the export; recorded, not hashed |
| `count` | integer, the number of rows in `pending` |
| `first_id`, `last_id` | smallest and largest outbox id in `pending`; both `null` when `count` is 0 |
| `bundle_sha256` | SHA-256 (hex) of `json.dumps(pending, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` encoded as UTF-8: rows only, `generated_at` excluded; it changes as receipts clear rows |

**Version identity (R-99, migration 0025, built 2026-11-23).** A `frozen_thesis` payload MAY carry `analyst_identity` = exactly `{status, vendor, model, prompt_version, prompt_sha256, prompt_files, source}`. Rules, checked in `bundle.check_identity` AND by CHECK constraints in the database: `declared` needs vendor and model, `partial` at least one of vendor, model, prompt_version, `undeclared` none (null values, never invented); `source` is `person_declaration`; `prompt_sha256` (64 hex) and `prompt_files` are both set or both empty; text is NFC-normalised and refuses control, format (Cf) and line-separator characters. It sits beside `content`, NOT inside it, so `content_hash` is the same whichever model or prompt wrote the thesis, and bundles from before the stamp (no key) still verify. `bundle_sha256` covers it and detects accidental corruption only (unkeyed hash). Ingest stores it in `registrar.version_analyst_identity` (one row per version, append-only by privilege and trigger). A trigger lets a row be inserted only in the transaction that created its version (version row `xmin` = current transaction), so identity cannot be attributed to an existing version later; ingest does both in one transaction, so a replay is a duplicate and writes nothing (limit: a version created in a savepoint is refused). Versions with no stamp have no row and the view `registrar.version_analyst` reads them as `unknown`; nothing is back-filled or rewritten. The values are the person's declaration in Analysts, unverified, like Counsel's vendor. `registrar track-record --by-analyst-version` splits the live cohorts by (status, vendor, model, prompt version, prompt hash) of the COUNTED version; groups are never merged, so n is per Analyst version; combined with `--replay-mode historic_approx` it is refused (replays have no Analyst version). Other reports do not group by it. Counsel's prompt version is NOT yet stamped on verdicts (R-99 other half). Deploy order: Registrar code, `registrar migrate` (0025), `registrar doctor`, then the Analysts change; an older Registrar refuses the extra payload key.

**Bundle checks (before any row is read).** The Registrar refuses the whole bundle, writes nothing and prints the reason, if: `envelope` or `pending` is missing; `format` is not `analysts-outbox/1`; `instance_id` is malformed; `count` differs from the number of rows; `first_id` or `last_id` differ from the rows' smallest and largest id (or are not `null` for an empty bundle); the recomputed `bundle_sha256` over the rows as parsed differs from the envelope's. Unknown keys inside `envelope` or at top level are refused too, so a format change is noticed. An empty bundle (`count` 0) is valid and a no-op.

Actor names are not in the rows and will not be added (final): `lifecycle` payloads carry `actor_role` only; names exist only in Analysts' local tables.

**ROW** (the outbox row as printed):

| Field | Type / rule |
|---|---|
| `id` | integer, the outbox id in that `analysts.db`; unique and increasing there; **the filing id** |
| `thesis_id` | integer, the local id of the thesis in that `analysts.db`; the **lineage** key together with the source (the instance id) |
| `kind` | `frozen_thesis`, `counsel_verdict` or `lifecycle`; anything else is refused (there is no `report` kind: analysis requests are never filed) |
| `payload` | object, per kind below |
| `at` | UTC `YYYY-MM-DDTHH:MM:SSZ` (second resolution), the time the row was queued |

**`frozen_thesis` payload** (written by `request-counsel`, one per frozen version): `thesis_id` (must equal the row's), `version` (integer from 1), `content_hash` (64 hex: SHA-256 of the canonical JSON of `content`: `json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`), `origin` (`analyst`, `user` or `earnings_filter`; must equal `content.origin`),
`content` (the thesis, below), `shadow_track` (always `true`; the Registrar tracks every filed version whatever the flag says and records an anomaly if it is not `true`), `frozen_at` (UTC time).

**`content`** field by field and where the Registrar stores it:

| `content` field | Rule on the Analysts side | Registrar column / use |
|---|---|---|
| `subject` | one upper-case ticker | `lineages.subject`; all events' subject |
| `instrument` | `stock` or `etf` | `thesis_versions.instrument` |
| `direction` | `long` or `short` | `direction`; sign of every return |
| `origin` | `analyst`, `user` or `earnings_filter` (section 18), fixed for the lineage | `lineages.origin` (a later version with another origin is refused) |
| `claim`, `invalidation` (300), `rationale` (2000) | the Analyst's text | stored, labelled `llm_authored`, never scored, never published |
| `horizon_sessions` | 1-60 | `horizon_sessions` (a tracking point) |
| `benchmark` | one ticker (SPY or a sector ETF) | `benchmark` (the per-thesis benchmark; no benchmark map in `rules` any more) |
| `success` | `{metric: excess_return or return, threshold_pct > 0, window_sessions <= horizon}` | `success_json`; the label rule (section 6a) |
| `plan` | below | `plan_json` |
| `as_of` | UTC, not after `frozen_at` | `as_of`; reference date for `last_close` |
| `evidence[]` (>= 1) | `{source: datafeeder/newsfeeder/eventhub, ref, known_at <= as_of, what, quote?, time_estimated?}` | `evidence` rows: `source`, `ref`, `known_at`, `time_estimated`, `what` (`llm_authored`). **`quote` is not stored in the database** (outside text, rule; kept only inside the archived bundle file) |
| `risks[]` (>= 1) | the Analyst's text | stored, labelled |
| `confidence` | `low`/`medium`/`high` (a label, not a probability) | `confidence` (a grouping dimension) |
| `edge_assessment?` | `supported`/`weak`/`no_edge`; required when `origin` is `user` | `edge_assessment` (NULL for analyst theses without one) |
| `trigger?` | `{kind, ref}`; for a user idea `kind` is `idea` and `ref` the hub event id | `trigger_kind`, `trigger_ref` |
| `lens?` | `{name, version}` | `lens_name`, `lens_version` |
| `interpretation?` | text, at most 500 characters, no control characters; the idea restated as a testable claim (Analysts requires it for `origin` user; the Registrar accepts it for any origin and does not require it) | stored in the content copy only (no column) |
| `assumptions?` | list of 1 to 10 texts, each at most 300 characters, no control characters (same rule: required by Analysts for user theses, optional here) | stored in the content copy only (no column); covered by `content_hash` like every content key |
| `recommendation?` | `{action: enter\|wait\|avoid, reason: text <= 300, wait_for: text <= 300}`; `wait_for` required when `action` is `wait`, refused otherwise; no other key (added 2026-11-21) | stored in the content copy only (no column); `thesis list --action` and `report weekly` group by `action`; llm_authored text, never scored |
| `earnings?` | `{next_report_date: YYYY-MM-DD or null, inside_window: true/false/null, source: datafeeder\|unknown}`, exactly these keys; `inside_window` null when the date is null (added 2026-11-21) | stored in the content copy only (no column) |
| `sample?` | `{n, description, universe}` | stored in the content copy, not graded |
| `memory_claims?` | short texts | stored in the content copy |
| `data_quality[]` | flags among `delayed, unofficial, time_estimated, revised_possible, small_sample, stale, survivorship_risk, llm_memory` | `data_quality_json`, a grouping dimension |

**`plan`:** `entry` (1-3 conditions, all must hold, the same session), `entry_window_sessions` (1-20: how long the entry may wait, else the plan lapses), `exit` (optional, 0-3 conditions, any one closes early), `stop` and `target` (one condition each; **required, unless `success.metric` is `excess_return`**, where each is optional: either, both or none may be present, and when present it is validated as always. A relative claim has no natural absolute price level; with neither, the simulated position is held until an `exit` condition, `max_holding_days` or delisting), `max_holding_days` (1-90, **calendar days** after entry).
A condition is `{type, level}` for `price_above`, `price_below` (touched in a session), `close_above`, `close_below` (daily close), level > 0; or `{type, pct, from}` for `pct_move_up`, `pct_move_down`, pct > 0, `from` in `entry` or `last_close` (`entry` is refused inside `entry`). A long's stop is `price_below`/`close_below`/`pct_move_down`, its target the up types; a short mirrors.
There is no market-order entry and no `plan_rationale` any more. How the simulator reads each condition is in section 7.

**`counsel_verdict` payload:** `version`, `content_hash` (both must name a frozen version already filed under this lineage), `verdict` (`approve`, `require_changes`, `reject`), `concerns[]` (short texts, required unless `approve`), `reasoning` (<= 1000), `model`, `vendor`, `at`. No round number is sent: the Registrar derives `round` as the ordinal of the verdict within the lineage by outbox id.
Stored as `counsel_verdicts`; `concerns` and `reasoning` are labelled `model_authored`, never scored.

**`lifecycle` payload:** `to_state`, `from_state` (never null in a filed row), `version`, `content_hash`, `actor_role` (`analyst`, `counsel`, `operator`), `note`, `at`. States are the Analysts' (`submitted_to_counsel`, `disputed`, `approved_by_counsel`, `shelved`, `withdrawn`, `presented_to_user`, `user_accepted`, `user_declined`, `expired`; `draft` and `revising` are never filed). There is no actor name, only the role.

**Ingest: `registrar filing ingest BUNDLE [--receipts-out FILE]`.** The envelope is verified first (bundle checks above). There is no `--source` option (user decision 2026-11-10): the envelope's `instance_id` is always the stored `source` key, in the database, in reports and in receipts (Analysts only accepts that), so one `analysts.db` can never split into two keys and no label exists to be mismatched. Lineage identity is `(source, thesis_id)`. Rows are processed in `id` order, one transaction per row. Per row:
1. **Parse and check shape** (kind known, payload fields exactly as above, times valid, `frozen_at <= client_received_at`). Failure: `refused`, with a reason code.
2. **Idempotency by id.** Key `(instance_id, outbox id)` (the source is the envelope's instance id). Row hash `row_hash` = SHA-256 of canonical JSON of `{id, thesis_id, kind, payload, at}`. A replay with the same hash is `duplicate`: nothing is written and the same receipt is printed again. The same key with another hash is `refused` as `conflict` (tamper). A recreated `analysts.db` has a new instance id, so restarted ids cannot collide.
3. **Hash check (frozen_thesis).** Recompute the SHA-256 of `content`; it must equal `content_hash`; `origin` must equal `content.origin`; `thesis_id` must equal the row's; `(source, thesis_id, version)` already filed with another hash is `conflict`; a version whose origin differs from version 1 of the lineage is `refused`; `trigger.kind == analysis_request` is `refused`; each evidence `known_at <= as_of <= frozen_at` or `refused` (look-ahead); at least one evidence item and a complete plan (all required fields), else `refused`.
4. **Apply.** One transaction: the bundle is archived once (`REGISTRAR_HOME/filings/<sha256>.json`, mode 600, never deleted by the tool), the `filings` row is written, and for a `frozen_thesis` the lineage (if new), the version (with `quote` stripped from the stored copy), its evidence rows and **one `sim_orders` row in state `pending`** are written. A verdict or a lifecycle row is written to its own table.
5. **Order dependencies.** A `counsel_verdict` whose version is not yet filed (partial bundle) is `held`; it stays `held` (never expiring, never applied by a later ingest, even of its freeze) until a human releases it with `registrar gate release` (a logged action: who, when, why; append-only `filing_releases`; only the `registrar_release` database role can write it, its DSN lives only in `<home>/secrets/release.env` mode 600 or the environment, and the command needs the filing number typed at `/dev/tty`; migration 0023 adds a trigger that refuses a verdict row for a held filing without a release row; against an agent running as the same OS user this is not a barrier unless `release.env` belongs to another OS user or the DSN is entered at a prompt, see usage.md 4a); a verdict whose hash differs from the filed version's, or whose `at` is before the version's `frozen_at`, is `refused`. A `lifecycle` row naming a version that was never frozen (a `draft` or `revising` version withdrawn before any freeze; Analysts files `withdrawn` from those states) is **applied but marked `version_filed = false`**, attached to the lineage if one exists, otherwise kept as `unattached` (key `(source, thesis_id)`); it creates no lineage and no simulated order, because only frozen versions are filed. A lifecycle row whose version is filed must carry the same hash or it is `refused`.
6. **Receipt.** Only `applied` and `duplicate` rows get a receipt: `registrar_ref = "rg1:<instance_id>:<id>:<first 12 hex of row_hash>"` (at most 100 characters). `held` and `refused` rows get none and so stay pending on the Analysts side; the ingest summary lists them with reasons, and `registrar filing status` reprints them.

**Receipts file** (`--receipts-out`, also printed): `{"source": INSTANCE_ID, "receipts": [{"filing_id": N, "registrar_ref": "..."}], "held": [{"filing_id", "reason"}], "refused": [{"filing_id", "reason"}], "duplicate": N, "bundle_sha256": "..."}` (`source` = the envelope's instance id, as Analysts requires; `bundle_sha256` = the envelope's hash of the rows ingested).
The user (or the Operator under approval) then runs `analysts filing confirm --receipts-file FILE` (all receipts recorded or none; a per-row `analysts filing confirm N --registrar-ref REF` also works). Held and refused rows are not in the file and stay pending.

**Append-only filing log.** `filings(id, source, outbox_id, kind, source_thesis_id, row_hash, row_at, bundle_sha256, client_received_at, status applied|held|refused, reason, registrar_ref)` with `UNIQUE(source, outbox_id)`; a later change of a held row (applied, only after a human release) is a row in `filing_events(id, filing_id, at, status, reason)`; the current status is the latest event.
**Late filing.** The outbox accumulates until someone ingests it. `client_received_at` is the ingesting process's own clock, an unverified client claim kept for audit (only the server-stamped `ingest_time` serves a cut, a grade or an ordering); `lag = client_received_at - frozen_at` is stored (informational) and a version beyond `rules.max_ingest_lag_hours` (the user's; example 24, labelled) is flagged `late_filed`. Late versions are simulated from `frozen_at` like any other, are included in reports by default, are counted in the report header and can be left out with `--exclude-late`.
**Who runs ingest.** The user, or the Operator under the user's approval (the command is never allowlisted). It is deliberately not a cron job for now; whether it should become one is open (section 12).

## 4. Who may write what, and why no agent has a free write path

| Actor | Registrar access |
|---|---|
| The person at the CLI (the user) | everything: rules, tokens, filing ingest, decisions, real-order reports and corrections, voids |
| cron | `simulate`, `track`, `label`: deterministic jobs only, no thesis or report content |
| Operator | one audited path: `registrar filing ingest`, `registrar decide` and the `registrar report-*` commands, run as a Bash command **under the user's approval** (below) |
| Analyst | read only; no write route of any kind (its outbox lives in `analysts.db`, which the Registrar never opens) |
| Counsel | read only; its verdict reaches the Registrar only through the outbox bundle |
| Feeders, EventHub | none |

**The defined path.** The user tells the Operator what happened ("I bought 10 NVDA at 121.40 at 10:02"); the Operator composes the exact `registrar report-fill ...` command and the user approves it.
- These commands are **never allowlisted** in the Operator's Claude Code permissions, so each call shows the exact command and waits for a yes.
- Each write creates its row plus an **audit row**: actor `operator` or `user`, UTC time, full argv, the user's quoted words (`--user-said`, required for the Operator path), and the resulting ids.
  `registrar audit --since` lets the user review every row.
- **Fallback and corrections:** the user may run the same commands directly in the CLI at any time. A wrong row is never edited: `registrar void ROW_ID --reason` (user only, TTY) appends a voiding row, then the correct fact is reported again. Voided rows are excluded from analysis, never deleted. Filed rows (theses, verdicts, lifecycle) are facts from the Analysts side and are not voidable; a wrong filing is answered by a new version on the Analysts side.
- **Idempotent:** each report has a content key (order, kind, time, quantity, price); an identical replay is refused, so a retry or a replayed session cannot double-record. Filing is idempotent by `(source, outbox id)` (section 3a).
- **No `confirm` step** for real orders: recording one is recording a fact the user reports, the user already approves the exact command, and a wrong row is fixed by void-and-redo.

**Why no agent has a free write path.** The Registrar is the evidence for judging the agents. If the Analyst could file or edit its own theses, or choose which ones count, the track record would measure the filter, not the Analyst
(selection bias; also prompt-injection risk, since agents read outside text). So: no REST write route and no MCP write tool exist (a test asserts it, as in EventHub); the REST layer, when it comes, is read-only.
The honest limit: an agent with a shell on the same machine could still run the CLI, and the bundle is produced from a local file the Registrar cannot authenticate. The controls are (1) the unlisted-command approval prompt, (2) the audit row with the user's quoted words, (3) the database file owned by the user and void restricted to a TTY, (4) the hash and consistency checks at ingest and the late-filing flag.
The simulated side needs no write path at all: it is created by filing, by rule, not by anyone's choice.

## 5. Data model

All times UTC ISO-8601; prices and quantities TEXT decimals. Every table has `ingest_time`. Tables are append-only. Ids are Registrar-local integers; the source ids are kept as `(source, source_thesis_id, version)`.

```
rules(version INT PK, params_json, created_at, note)                  -- the user's politics: slippage_bps, commission, notional, tracking sessions [1,5,20,60], barrier defaults,
                                                                      -- min_sample, tie_rule ('stop_first'), max_ingest_lag_hours
filings(id PK, source, outbox_id, kind, source_thesis_id, row_hash, row_at, bundle_sha256, client_received_at, status, reason, registrar_ref, UNIQUE(source, outbox_id))   -- section 3a
filing_events(id, filing_id, at, status, reason)
lineages(id PK, source, source_thesis_id, subject, origin CHECK analyst|user|earnings_filter, first_filing_id, ingest_time, UNIQUE(source, source_thesis_id))
                                                                      -- THE THESIS: the unit counted in hit rates (section 6a)
thesis_versions(id PK, lineage_id, version, filing_id, frozen_at, as_of, content_hash, subject, instrument, direction CHECK long|short, benchmark, horizon_sessions,
                success_json, plan_json, confidence, edge_assessment NULL supported|weak|no_edge, trigger_kind NULL, trigger_ref NULL, lens_name NULL, lens_version NULL,
                data_quality_json, claim, invalidation, rationale, risks_json, content_json, late_filed, UNIQUE(lineage_id, version))
                                                                      -- content_json = the frozen content WITHOUT evidence quotes; hash verified against the original at ingest
                                                                      -- origin is the lineage's (equal in every version); claim/rationale/risks are llm_authored text, stored, never scored
plan_refs(id, version_id, price, session_date, bars_asof, computed_at, rule_version)
                                                                      -- last regular-session close at or before as_of (DataFeeder, asof); reference for pct from last_close and for slippage when no level
evidence(id, version_id, source, ref, known_at, time_estimated, what)  -- ids, times, flags; `what` is the Analyst's short text (llm_authored); NO quotes, no outside text
counsel_verdicts(id, version_id, filing_id, round, at, verdict approve|require_changes|reject, concerns_json, reasoning, model, vendor, content_hash)
                                                                      -- model_authored text; round = ordinal within its version (max + 1; unique per version; one verdict per filing); "before outcome" is computed (G1), not stored
lifecycle(id, lineage_id NULL, source, source_thesis_id, version, version_filed, content_hash, from_state, to_state, actor_role, note, at, filing_id)
decisions(id PK, lineage_id, version_id NULL, decided_at, kind taken|declined|set_aside, actor, user_said, argv, voided_by)    -- the user's stance; gates nothing; one active per lineage
sim_orders(id PK, version_id UNIQUE, side, notional, qty, state pending|open|closed|expired, opened_at, rule_version)       -- exactly one per filed VERSION, created at ingest
sim_fills(id PK, sim_order_id, role entry|exit, price, qty, commission, slippage_bps, price_basis, filled_at, bars_asof, rule_version)
real_orders(id PK, version_id NOT NULL, role entry|exit, closes_order_id NULL, symbol, side buy|sell, qty, order_type market|limit|stop|stop_limit, limit_price NULL, stop_price NULL,
            placed_at, broker, account, reported_at, reported_via operator|cli, relied_content_hash, voided_by)
real_status(id PK, real_order_id, status placed|partial|filled|cancelled|not_executed|expired, status_at, note, reported_at, voided_by)
real_fills(id PK, real_order_id, qty, price, filled_at, commission, fees, currency, reported_at, voided_by)
real_notes(id PK, real_order_id, deviation_code NULL, deviation_note, reported_at, voided_by)     -- why it differed from the plan
real_exits(id PK, exit_order_id, exit_reason stop_hit|target_hit|time_exit|discretionary, reported_at, voided_by)
tracking(id, sim_order_id, rule_version, session_n, asof_session, price, ret, bench_ret, excess, computed_at, bars_asof)   -- session_n in {1,5,20,60} plus the version's horizon_sessions and success.window_sessions
excursions(sim_order_id, rule_version, mfe, mae, mfe_session, mae_session, barrier_hit none|stop|exit|target|time, barrier_session, exit_price, computed_at)
outcomes(id, version_id, rule_version, labelled_at, window_start, window_end, ret, bench_ret, excess, metric_value, mfe, mae, barrier_hit, trade_ret, label)
                                                                      -- label: hit | miss | not_triggered | no_data (section 6a); one per (version, rule_version); PER VERSION, never rolled up here
audit(id, at, actor, command, argv, user_said, result)                -- every write command, including cron jobs
-- views (derived at read time, never stored, so nothing is rewritten): lineage_rep (the version that represents each lineage), lineage_status, current_status of each real order
```

### Fields and allowed values of a real order

| Field | Allowed values / meaning |
|---|---|
| thesis link | required, explicit: `--thesis REF` (lineage id or `SOURCE:THESIS_ID`) and optional `--version N`; default version = the one Counsel approved and the Operator presented (else the latest version, with a warning). The row stores `version_id` and the `content_hash` the user relied on. One lineage may have several real orders (scale in, scale out) |
| `role` | `entry`, `exit`; an exit names the entry it closes (`closes_order_id`) |
| `side` | `buy`, `sell` (a short thesis enters with `sell`) |
| `order_type` | `market`, `limit`, `stop`, `stop_limit`; `limit_price`/`stop_price` when applicable |
| `status` | `placed`, `partial`, `filled`, `cancelled`, `not_executed`, `expired`; the current status is the latest unvoided `real_status` row; history stays |
| fill | `qty` (> 0), `price` (> 0), `filled_at`, `commission`, `fees` (other fees), `currency`; fills for an order may not sum above its `qty` (refused) |
| `deviation_code` (optional) | `price`, `size`, `timing`, `skipped_condition`, `extra_condition`, `other`; `deviation_note` is the user's words, stored, never scored |
| `exit_reason` | `stop_hit`, `target_hit`, `time_exit`, `discretionary` |
| computed, never typed | `avg_fill_price`, `fees_total`, `slippage_bps_vs_plan` = signed against the direction (positive = worse for the user) versus the plan's level for the entry condition, else `plan_refs.price`; `entry_delay` = first fill minus the simulated entry time; `net_ret` after fees |

### Key points
- **Thesis <-> orders:** simulated order via `sim_orders.version_id` (one per filed version), real orders via `real_orders.version_id`. A fill with no thesis cannot be reported (no orphans by construction).
- **Frozen at filing:** version, evidence and (later) verdicts are written from a hash-verified bundle row; the Analysts' `content_hash` covers the whole frozen content and is stored and shown by reports; the archived bundle file proves it. A real report stores the hash it relied on.
- **Outcome rows are written once per `(version, rule_version)`**; a new rule version adds rows, it never rewrites old ones.
- **Real vs simulated are separate tables**; reports always print both, never blend them silently.
- **Origin** is on the lineage and is a filter and grouping everywhere (section 8).

## 6. The comparison: simulated vs real

`registrar report compare THESIS_REF` prints, side by side: the simulated round trip of the version the user acted on (entry price after slippage, exit, return, excess vs benchmark, MFE/MAE, barrier hit) and the user's real result
(average entry and exit, quantity, fees, net return, `slippage_bps_vs_plan`, entry delay, exit reason, deviation notes, the status of every real order).
**Execution quality** = real net return minus simulated return on the same version, split into entry difference, exit difference and fees. Positive means the user's execution helped; negative, it hurt.
Rules and limits: percent returns (sizes differ, so sizing is not compared); the simulated entry follows the plan's entry conditions (section 7), so a real entry at another time shows up as timing, not as error; a real order with status `not_executed`,
`cancelled` or `expired`, or no real order at all for an accepted or taken thesis, shows as "missed", with the simulated result as the cost or benefit of not acting. `registrar report execution [--by ...]` aggregates this with `n` and the small-sample flag (G5), counting each lineage once (section 6a).

## 6a. Counting rule: one thesis, counted once (user decision 2026-11-10) and the report by origin

**Rule.** A thesis is counted **once** in every hit rate, scorecard and execution aggregate. The unit is the **lineage** (all filed versions of one `(source, thesis_id)`), and it is represented by one version:
1. the **highest version that Counsel approved** (`approve` verdict whose `content_hash` equals the version's); in Analysts a thesis can only be approved at its last version, so this is its last version;
2. if Counsel never approved it: the **final version that received a verdict** (disputed, shelved or withdrawn after dispute);
3. if no version ever received a verdict: the lineage is `pending_counsel`, left out of hit rates and listed in the report header; if it ended `withdrawn` without any verdict, its last filed version represents it and is flagged `no_verdict`.

The representative is chosen by a read-time view (`lineage_rep`) from filed rows, so a new version arriving later changes the view, never a stored row. Origin comes from the lineage.
**Why.** Each Counsel round freezes a near-copy of the same idea. Counting each version would turn one idea into two or three observations, inflate the sample size `n`, make the intervals look narrower than they are, give more weight to ideas Counsel disputed, and the copies overlap in time and prices so they are not independent.
Counting the approved version also measures what the pipeline would actually have put in front of the user.

**Shadow tracking is per filed version, reports roll up per lineage.** Every filed version gets its own simulated order, tracking, excursions and outcome (as Analysts queues them), so the whole Counsel conversation can be analysed. Headline reports (`scorecard`, `by-origin`, `execution`, `export --lineage`) read only the representative version's outcome and sim order, once per lineage.
`registrar report versions` and `registrar report counsel` read per-version data (v1 vs final, did a revision help, did approved beat rejected versions of the same idea) and are labelled **per version, not counted, not independent**. Real orders link to the version the user acted on; the comparison uses that version's own simulated order; in the rolled-up execution report a lineage with real orders on a non-representative version is counted once, with the version it was traded on, and flagged.

**Label (my interpretation, change if wrong).** For each version the Registrar applies the thesis's own `success {metric, threshold_pct, window_sessions}` to the simulated entry: window starts at the entry fill, ends at the close `window_sessions` sessions later; `metric_value` = return (or excess return over the thesis's benchmark) in percent, sign-adjusted for direction (a short wins when the price falls); `hit` if `metric_value >= threshold_pct`, else `miss`; entry never triggered within `entry_window_sessions`: `not_triggered`; missing bars: `no_data`. The label is the market claim, independent of stop/target/exit; the trade result under the plan's barriers is stored separately (`trade_ret`, `barrier_hit`). `not_triggered` is reported with its count and is not a hit or a miss.

**`registrar report by-origin [--rule-version N] [--since DATE] [--exclude-late]`** (lineages counted once), per origin `analyst`, `user` and `earnings_filter` (never merged), and for `user` split by `edge_assessment` (`supported`, `weak`, `no_edge`):
- lineages filed, `pending_counsel`, matured, `not_triggered`, hits and misses, hit rate with a Wilson interval, mean and median excess return, MFE/MAE medians;
- Counsel mix: share approved, require_changes, rejected (representative's last verdict), average rounds used;
- execution (taken or accepted lineages only): count with real orders, missed, mean execution quality, mean `slippage_bps_vs_plan`, mean entry delay;
- a difference line (user minus analyst) only when both groups reach `rules.min_sample`; otherwise `insufficient`. Always printed: n, the small-sample flag, the non-independence warning for overlapping windows, and the note that user ideas are a self-selected set, so the comparison is descriptive.
User ideas that the Analyst found weak (`weak`, `no_edge`) are filed and shadow-tracked like any other and appear in their own row, which answers whether the Analyst's doubts were right.

## 7. Simulated orders (shadow)

Created **automatically at filing for every filed version**, whatever Counsel's verdict or the user's decision (approved, rejected, declined, shelved, withdrawn); not chosen by any agent. They live only in the Registrar and are filled by rules, never by a human.
`simulate` runs the plan on daily bars (DataFeeder REST, `asof` = now), starting with the first regular session **after `frozen_at`** (a version frozen after the close starts next day), never the same-day past. Ingest itself is offline; `plan_refs` is computed by `simulate` (needs prices).

**Impossible bars** (user decision 2026-11-30): a bar with a price of 0 or less, or an open or close outside low..high, is ignored only when it is older than the version's reference price (last close at or before `as_of`), for the subject and the benchmark; the job summary names it under `skipped_bars`. One on the reference date or later stops that version, as before. A bar that is not readable or not finite always stops it.
- **Conditions** (a simulator reading of the Analysts vocabulary; Analysts only defines the shapes):
  `price_above/below L`: touched when the session's high/low crosses L; fill at L, or at the open if the session gaps through L. `close_above/below L`: true when the session close is beyond L; the fill is at the **next session's open** (the close is known only at the close).
  `pct_move_up/down p from last_close`: level = `plan_refs.price * (1 +/- p/100)`, then as `price_*`. `pct_move_* from entry` (stop, target, exit): level from the entry fill price, then as `price_*`. `pct` is read as percent (assumption, not verified).
- **Entry:** all `entry` conditions must hold in the **same** session (no latching across sessions), checked for sessions 1 to `entry_window_sessions` after `frozen_at`; with several `price_*` conditions the fill is at the last level reached (open on a gap); any `close_*` condition moves the fill to the next open. If it never triggers the order is `expired` and the label `not_triggered`. No next bar yet: `pending`; `simulate` retries.
  **Plus slippage** (`rules.slippage_bps`, against the direction: long buys higher, short sells lower), measured on the fill price.
- **Size:** notional from `rules` (example: 1,000 per thesis, labelled); fractional quantity allowed. Costs: `rules.commission` per order (example, labelled). Open (Q6): fixed notional or mirroring the real size.
- **Barriers** after entry, checked per session on daily bars in the order **stop, then `exit`, then target** (pessimistic: if stop and target are both inside one day's range, **the stop counts**). Same fill rules as the entry conditions; a gap through a level fills at the open.
  **Time barrier = `max_holding_days` calendar days after the entry date:** exit at the close of the last session on or before that calendar date (Analysts counts calendar days; this is its choice, kept).
- **Tracking at 1, 5, 20 and 60 sessions** after entry, plus the version's `horizon_sessions` and `success.window_sessions`: price, return, benchmark return (the thesis's `benchmark`) and excess, regardless of exits. **MFE/MAE** of the daily high/low path versus the entry price, with the session each occurred.
- A simulated exit writes a simulated fill; the trade result comes from the round trip, the label from the success rule (section 6a).
- Everything stores `bars_asof` and `rule_version`, so a rerun on revised bars is a new row (G2), not an overwrite.

## 8. CLI (library first; the CLI is a thin wrapper; exit codes for cron)

`THESIS_REF` = a lineage id, or `SOURCE:THESIS_ID`; `--version N` picks one version where it matters.

```
registrar init                                    create REGISTRAR_HOME (default ~/.registrar), the database, the filings archive dir, rules example seed (labelled)
registrar rules show | add --from FILE            the user's politics; add creates a new version
registrar filing ingest BUNDLE [--receipts-out FILE]    read an `analysts filing pending` bundle (section 3a); idempotent; prints receipts   (Operator path under approval, or user; not cron)
registrar filing status [--instance INSTANCE_ID]          held and refused rows with reasons, counts, last ingest per source
registrar thesis show THESIS_REF [--version N] | list [--subject S] [--origin analyst|user|earnings_filter] [--edge supported|weak|no_edge] [--status STATE] [--verdict V] [--instance INSTANCE_ID] [--versions]
registrar decide THESIS_REF --as taken|declined|set_aside --user-said "..."       the user's stance (audited)
registrar report-order --thesis REF [--version N] --role entry|exit [--closes ORDER_ID] --symbol S --side buy|sell --qty Q --type market|limit|stop|stop_limit
                       [--limit-price P] [--stop-price P] --placed-at T [--broker B] [--account A] [--deviation-code C --deviation-note "..."] --user-said "..."
registrar report-fill ORDER_ID --qty Q --price P --at T [--commission C] [--fees F] [--currency USD] [--deviation-code C --deviation-note "..."] --user-said "..."
registrar report-status ORDER_ID --status placed|partial|filled|cancelled|not_executed|expired [--at T] [--note "..."] --user-said "..."
registrar report-exit ENTRY_ORDER_ID --reason stop_hit|target_hit|time_exit|discretionary --qty Q [--type ...] [--price P --at T --commission C --fees F]   creates the exit order, with its fill if price/at are given
registrar report-note ORDER_ID --deviation-code C --deviation-note "..."          add a deviation note later
registrar void ROW_ID --reason ...                voids any real, decision or note row by appending; user only, TTY
registrar audit [--since DATE]                    every write, with actor and quoted words
registrar simulate [--asof DATE]                  plan_refs, open pending shadow entries, close barrier hits; cron, after the close
registrar track [--asof DATE]                     tracking, MFE/MAE; cron
registrar label [--rule-version N]                outcomes for matured versions; cron
registrar missing                                 accepted/taken lineages with no real order; real orders with no fill and an old status; fill sums above qty; held filings; lineages pending_counsel for long
registrar report scorecard [--by origin|edge_assessment|confidence|trigger_kind|instrument|direction|subject|counsel_verdict|vendor|model|data_quality] [--origin O] [--rule-version N] [--exclude-late]   one line per lineage, counted once; always prints n and the small-sample flag
registrar report by-origin [--rule-version N] [--since DATE] [--exclude-late]     hit rates and execution per origin, user split by edge_assessment (section 6a)
registrar report compare THESIS_REF [--version N]  simulated vs real, side by side (section 6)
registrar report execution [--by origin|...] [--origin O]    execution quality aggregated, counted once per lineage
registrar report versions THESIS_REF | --all      per-version data of the Counsel rounds (labelled: per version, not counted)
registrar report counsel                          verdicts vs later outcomes, per version, with the lineage view beside it
registrar report thesis THESIS_REF                lineage, versions, plan, verdicts, lifecycle, evidence refs, both order sets, tracking, outcomes
registrar export --format csv|parquet [--per-version]   flat analysis table for research (lineage rows by default, `origin` included)
registrar tokens create|list|revoke               REST read tokens (later), local CLI only
registrar doctor                                  schema, rules, last bars asof, rows with status/fill mismatch, archive files vs filings, quote-free check, unattached lifecycle rows
```
No `prune`/`delete` command exists. Cron lines (example): `simulate` after the close; `track` and `label` nightly. Each job writes `audit` and publishes to EventHub on completion or failure. All `report-*`, `decide`, `filing ingest` and `void` are manual commands.

## 9. Interfaces, EventHub, tokens

- **Read path for the Analyst, Counsel and Operator** (later, after the CLI works): REST `/v1` read-only with `rg_` tokens (scope `read`, created only at the CLI; the feeders' token tool copied)
  and an MCP server exposing `list_theses`, `get_thesis`, `get_scorecard`, `get_by_origin`, `get_comparison`. **No write route, no write tool.** Until then agents read through `registrar ... --json` commands
  (read commands only; the Operator's allowlist may include them, never `filing ingest`, `decide`, `report-*` or `void`). Model-authored fields are labelled (`llm_authored`, `model_authored`) in every reply, as Analysts labels them.
  Theses are **visible** to the Analyst by default (open question Q5; recommended: visible, see G6).
- **EventHub kinds** the Registrar will publish (the person registers them at the EventHub CLI before publishing; nothing seeds them, and the Registrar never creates a kind). Rules from EventHub's doc: `subject` is optional on every kind; a kind whose events have no ticker leaves `subject` out and carries its identity in `ref` (dedupe is `(source, kind, ref, subject)`, so a retry with the same `ref` is a duplicate, not an error); such a kind must be registered **without** `--watch-filtered` (a filtered kind matches on subject, so a subject-less fact would always be dropped as unwatched); `?subject=` cannot select empty-subject events, so consumers select them by `kind`/`source`. `ref` is built only from Registrar-local integer ids (stable because the tables are append-only) and fixed words, never a clock reading, so a retry always rebuilds the same `ref`. `lineage_id` and `version_id` are Registrar integers.

| Kind | Subject | Keys | `ref` |
|---|---|---|---|
| `thesis_filed` (one per filed version) | ticker | lineage_id, version_id, version, origin, direction, horizon | `<version_id>` |
| `verdict_recorded` | ticker | lineage_id, version_id, verdict, round | `<counsel_verdicts id>` |
| `lifecycle_recorded` | ticker when the row is attached to a lineage; none for an `unattached` row (never frozen) | lineage_id (omitted if unattached), version, to_state | `<lifecycle id>` |
| `filing_ingested` | **none** | source, bundle_sha256, applied, held, refused, duplicate | `<instance_id>:<bundle_sha256>` |
| `filing_refused` | **none** | source, filing_id, reason_code | `<instance_id>:<outbox id>` |
| `decision_recorded` | ticker | lineage_id, decision_id, kind | `<decision_id>` |
| `sim_order_opened` | ticker | lineage_id, version_id, sim_order_id | `<sim_order_id>` |
| `barrier_hit` | ticker | lineage_id, version_id, sim_order_id, barrier | `<sim_order_id>:<barrier>` |
| `order_reported` | ticker | lineage_id, version_id, real_order_id, role, side | `<real_order_id>` |
| `fill_reported` | ticker | lineage_id, real_order_id, fill_id | `<fill_id>` |
| `order_status_reported` | ticker | lineage_id, real_order_id, status | `<status row id>` |
| `order_exit_reported` | ticker | lineage_id, real_order_id, exit_reason | `<exit row id>` |
| `row_voided` | ticker (omitted if the voided row has no lineage) | lineage_id, row_id, table | `<voiding row id>` |
| `outcome_labelled` (per version; the roll-up is a view) | ticker | lineage_id, version_id, rule_version, label | `<version_id>:<rule_version>` |
| `job_failed` | **none** | job, reason | `<job>:<UTC date>` |

`filing_ingested` and `filing_refused` carry no subject (user decision 2026-11-10): the instance id and the bundle or outbox ids are in `ref` and in the keys the kind declares (`source` holds the instance id, never a label). `job_failed` has no ticker either. For the ticker kinds the ticker is the natural subject; whether to register them `--watch-filtered` is the person's choice: unfiltered, every fact is stored whatever the watch list says (the Registrar's own facts, the default recommendation); filtered, only watched tickers are stored, and a fact for an unwatched ticker is counted as `unwatched` and not stored. `lifecycle_recorded` and `row_voided` can lack a subject, so register them unfiltered. A subject-less kind is never filtered. Payload values are only ids, numbers and short enums; never the user's notes or quoted words, and never any thesis, verdict or evidence text.

Example, not a recommendation (the person runs these; the source token is bound with `eventhub tokens create registrar --scopes publish --source registrar --file PATH`; ticker kinds shown unfiltered, add `--watch-filtered` to any of them at will):

```
eventhub kinds add thesis_filed          --keys lineage_id,version_id,version,origin,direction,horizon --sources registrar
eventhub kinds add verdict_recorded      --keys lineage_id,version_id,verdict,round --sources registrar
eventhub kinds add lifecycle_recorded    --keys lineage_id,version,to_state --sources registrar
eventhub kinds add filing_ingested       --keys source,bundle_sha256,applied,held,refused,duplicate --sources registrar
eventhub kinds add filing_refused        --keys source,filing_id,reason_code --sources registrar
eventhub kinds add decision_recorded     --keys lineage_id,decision_id,kind --sources registrar
eventhub kinds add sim_order_opened      --keys lineage_id,version_id,sim_order_id --sources registrar
eventhub kinds add barrier_hit           --keys lineage_id,version_id,sim_order_id,barrier --sources registrar
eventhub kinds add order_reported        --keys lineage_id,version_id,real_order_id,role,side --sources registrar
eventhub kinds add fill_reported         --keys lineage_id,real_order_id,fill_id --sources registrar
eventhub kinds add order_status_reported --keys lineage_id,real_order_id,status --sources registrar
eventhub kinds add order_exit_reported   --keys lineage_id,real_order_id,exit_reason --sources registrar
eventhub kinds add row_voided            --keys lineage_id,row_id,table --sources registrar
eventhub kinds add outcome_labelled      --keys lineage_id,version_id,rule_version,label --sources registrar
eventhub kinds add job_failed            --keys job,reason --sources registrar
```

## 10. Guards

| # | Risk | Guard |
|---|---|---|
| G1 | **Look-ahead** | At ingest: each evidence `known_at <= as_of <= frozen_at <= client_received_at`, else refused. Simulation starts at the next session after `frozen_at`. **Verdict before outcome:** a verdict counts as before the outcome only if its `at` is later than the version's `frozen_at` and earlier than the version's simulated entry fill (or, if never triggered, earlier than the end of the entry window); and, since migration 0023, the server-stamped `ingest_time` of the verdict (or of its release, if later) is also earlier than that cutoff (a client-claimed `at` alone is not trusted); otherwise it is stored (dissent is never dropped), flagged `after_outcome` and left out of the Counsel grading. Late ingest is flagged (`late_filed`). A test fails the build if any simulation or label query lacks an `asof`/bound. |
| G2 | **Revised prices** | Bars read with the DataFeeder `asof` support (not yet verified); tracking/outcome rows store `bars_asof`; a rerun after a revision or split makes a new row; splits checked before labelling. |
| G3 | **Survivorship** | Ticker list stored with point-in-time membership; delisted names stay in the sample and a missing bar series is labelled `no_data`, not dropped. Only theses filed forward are graded; no backfill of "theses". |
| G4 | **Vague labels** | A version is refused at ingest without direction, horizon in sessions, benchmark, a numeric `success` rule and a complete structured plan (entry, stop, target, entry window, max holding days; stop and target only when the metric is not `excess_return`); the label comes only from the rule, never from text. Rationale, claim, concerns and deviation notes are stored, never scored. |
| G5 | **Small samples** | Every scorecard line prints `n` (lineages); below `rules.min_sample` (user's, example 30) it is flagged `insufficient` and no hit rate is shown; intervals, not bare percentages. Overlapping horizons are reported as non-independent. The same applies to the execution and by-origin reports. |
| G6 | **LLM memory of past events** | Only forward testing is clean; events older than the model's training data are not used as proof; labels never pass through an LLM. Whether theses are hidden from the Analyst until labelled is open (Q5). |
| G7 | **Forged or doctored record** | Append-only triggers on every table; write path audited (section 4); Analysts' `content_hash` verified at ingest and stored; `row_hash` per filing row; bundles archived by SHA-256; conflicting replays refused. Honest limit: the bundle comes from a local, unauthenticated file, so a backdated `frozen_at` is only detectable through the late flag and the evidence and verdict time checks. |
| G8 | **Real vs simulated confusion** | Separate tables; scorecards and compare reports label both; a real row can never be created without a thesis. |
| G9 | **Selection bias on what is graded** | Shadow tracking covers every filed version, including rejected, declined, shelved and withdrawn ones, and the user's weak ideas. Counsel is graded through `--by counsel_verdict`. No agent chooses what is tracked. Hit rates count each lineage once so Counsel rounds cannot multiply an idea (section 6a). |
| G10 | **Self-reported real data** | Real orders are what the user says; the Registrar cannot verify them against a broker. Reports flag missing and inconsistent data (`missing`, `doctor`); execution quality is only as good as the reporting. |
| G11 | **Outside text** | Evidence `quote` fields are never stored in the database (only in the archived bundle); model-authored text is labelled and never scored, selected by jobs or published to EventHub. |

## 11. Build order, each step with tests (no network; fixtures for bars)

1. **Skeleton:** config (`REGISTRAR_HOME`), clock, errors, schema + migration runner, append-only triggers. Tests: triggers refuse update/delete; migrations idempotent; no prune command exists.
2. **Filing ingest** (library, then `init`, `filing ingest|status`, `thesis show|list`). Fixtures are real `analysts filing pending` outputs generated offline in a temp Analysts home (not hand-written), plus tampered variants. Tests: envelope checks (unknown `format`, wrong `count`, wrong `first_id`/`last_id`, tampered row so `bundle_sha256` differs, malformed `instance_id`, unknown envelope key each refuse the whole bundle with nothing written; empty bundle is a no-op); a bundle from a recreated database (new instance id, ids restarted) files cleanly beside the old one; receipt refs are `rg1:<instance_id>:<id>:<12 hex>` within 100 characters and the receipts file `source` equals the instance id; there is no `--source` option (passing it is a usage error); hash mismatch refused; replay is `duplicate` with the same receipt; same id with another hash is `conflict`; verdict before its freeze is `held` and applied later; lifecycle row of a never-frozen draft is applied as unattached without creating a lineage or sim order; origin change across versions refused; `analysis_request` trigger refused; evidence after `as_of` refused; quote not in the database but present in the archive; one `pending` sim order per filed version; receipts only for applied/duplicate; a drift test reads Analysts' `thesis.py`, `store.py` and `cli.py` as text when checked out next to this repo (skipped otherwise; never imported).
3. **Rules, plan validation at ingest, decisions, audit, lineage view** (`rules`, `decide`, `audit`). Tests: representative version rule (approved, disputed-final, pending_counsel, withdrawn without verdict); each lineage counted once whatever the number of versions; verdict `after_outcome` flag; duplicate decision refused; audit row written; no write route exists.
4. **Real-order reporting** (`report-order|fill|status|exit|note`, `void`, `missing`). Tests: no thesis ref -> refused; fills above qty refused; identical replay refused; status history keeps order; void excludes the row from computed fields; exit names an entry; computed slippage sign for long and short; `user_said` required on the Operator path; default version is the approved one.
5. **Simulator** (fake bars). Tests: every condition type (touch, gap, close then next open, pct from last_close and from entry), several entry conditions in one session, entry window expiry, after-close freeze starts next session, stop and target same day -> stop, stop before exit before target, short side, time barrier in calendar days, pending when no bar, rerun idempotent.
6. **Tracking, MFE/MAE, outcomes** (fixed bar series, hand-computed expectations, SPY and a sector ETF benchmark, a split mid-window, a delisted name); success-rule label for long and short, `return` and `excess_return`, `not_triggered`.
7. **Reports:** scorecard, **by-origin**, `compare`, `execution`, `versions`, `counsel`, export. Golden-file tests, including a missed trade, a partial fill, a lineage with three versions counted once, a user idea with `no_edge`, and the insufficient-sample suppression.
8. **EventHub publishing** (fake hub): kinds registered check, idempotent `ref`, failure does not break a job.
9. **Cron wrappers + `doctor`**; then the read-only REST + MCP + `rg_` tokens (test: no write route/tool).
Real-API checks (DataFeeder `asof`) are manual, run by the user, and listed as such.

## 12. Decisions

From the interview of 2026-11-09 (still valid): shape minimal first; Registrar replaces the shadow tracker (no second tracker); swing edge first (about 5-20 sessions, benchmark SPY or the sector ETF, now per thesis); US stocks and ETFs only; grow our own news history (EDGAR backfill unchecked); delayed data (4b).

From the user on 2026-11-10 (scope correction, "we did a drift"): this is a prediction and analysis system. Real orders are executed manually by the user at the broker; the Registrar only registers them as reported. No automated trading yet; integration only when mature.
- **D1:** No ledger import and no change to the trading system (`agentic_trading`) for this scope. Import returns only when automation arrives (future, nothing built).
- **D2:** Real orders are reported by the user through both the Operator (audited `registrar report-*` command, user approves the exact command, never allowlisted) and the CLI directly (fallback, corrections). Audit rows, void-by-append and the no-free-agent-write-path rule stay. `registrar confirm` dropped.
- **D3:** Per real order the Registrar records fill price, quantity, time, status, fees, slippage versus plan, deviation notes and exit reason (section 5).
- **D4:** Every thesis is shadow-tracked automatically as a simulated order, whatever Counsel or the user decide; no agent chooses.
- **D5:** Declined theses are shadow-tracked (confirmed by the user).
- **D6:** The Registrar compares simulated and real results per thesis (execution quality).
- **D7:** The plan is structured conditions plus a written rationale, written by the Analyst. Counsel approves/rejects/requires changes and holds the veto; its verdict is stored before the outcome is known, so it is graded too. `analysts.db` is a working copy; the frozen versions, verdicts and lifecycle are copied into the Registrar.
- **D8:** Every real order links to a thesis by an explicit reference given by the user.

From the user on 2026-11-10 (second round, after the Analysts side was built):
- **D9:** The filing format follows what Analysts actually produces (the outbox rows exported by `analysts filing pending`, receipts by `filing confirm`); the Registrar never opens `analysts.db` (section 3a, section 14).
- **D10:** `origin` (`analyst` | `user`; `earnings_filter` added 2026-11-27, section 18) is in the data model, the CLI filters and `report by-origin` compares hit rates and execution by origin; user ideas the Analyst found weak are filed and shadow-tracked like any other.
- **D11:** Each thesis is counted once in hit rates, using the lineage rule of section 6a (latest Counsel-approved version, else the final disputed/shelved one); per-version data is kept for the analysis of Counsel rounds; shadow tracking runs per filed version and reports roll up per lineage. Reason: counting each version would multiply one idea and inflate the sample.
- **D12:** Pruning of the Registrar's data is manual only; the Analysts working copy is pruned manually after receipts; nothing is deleted automatically.
- **D13:** Analysis requests are reports, not theses: not filed, not graded.
- Kept from before: ties between stop and target on a daily bar count as the stop and stop gaps fill at the open; tracking always runs to 60 sessions; one active decision per lineage (a change is a void plus a new decision).

Interpretations I made (change any): the lineage rule's edge cases (`pending_counsel`, `no_verdict`); the label is the thesis's own success claim applied from the simulated entry (trade result stored separately); `last_close` = last close at or before `as_of`, `pct` is percent; close conditions fill at the next open; all entry conditions must hold in one session; stop, then exit, then target; late filing flagged but included by default;
evidence `quote` kept only in the archived bundle; the user's stance value `shelved` renamed `set_aside` because Analysts uses `shelved` for the round limit; ingest is a manual or approved command, not cron.

**Still open (the user's, not decided; do not fill in):**
- **OPEN: the exact edge hypothesis** (what makes a swing thesis, precise horizon and benchmark per thesis kind). The example `rules` stay generic until this is set; the Analysts format has no free "kind" tag, so grouping is by `trigger_kind`, `confidence`, `edge_assessment` and the other fields until one exists.
- **OPEN: the ticker list / groups.** Nothing assumes a universe.
- **OPEN Q6:** simulated size and costs: fixed notional per thesis, or mirror the real size when one exists? Slippage example (5 bps)? Both are the user's.
- **OPEN Q7:** one portfolio or several (IBKR aggressive, Actinver conservative)? Does each need its own benchmark rule? (`real_orders.account` is stored either way.)
- **OPEN Q8:** evidence composition. What is built carries evidence references only (`source`, `ref`, `known_at`, `what`), no numbers; whether the Registrar additionally pulls a numeric snapshot from the feeders is undecided.
- **OPEN Q5:** hide a thesis from the Analyst until labelled, or show everything? Recommended: visible (the Analyst's "what did we already think" context is useful, and forward testing already guards G6).
- **OPEN: models and budget** for the Analyst and Counsel (their side; no Registrar cost beyond prices).
- **OPEN: manual-trade linking** is by explicit `--thesis` reference; whether a symbol-and-time suggestion should ever help the user pick it is not decided (no automatic link meanwhile).
- **OPEN (small):** whether `filing ingest` should ever run from cron; the value of `rules.max_ingest_lag_hours`.

## 13. Not verified

Nothing here has run. The filing format was derived by reading Analysts' `store.py`, `thesis.py`, `cli.py` and `docs/analyst.md` on 2026-11-10; `analysts filing pending` was not executed, so its exact stdout (key order, null handling) is as read from the code, and Analysts' reported 234 passing tests were not re-run.
The envelope (`analysts-outbox/1`), the `rg1:<instance_id>` receipt form and `--receipts-file` were taken from the Analysts doc, `store.py` (`pending_bundle`, receipt checks) and the hand-off message; the Analysts side was not run by me, so the exact stdout (key order, null handling, the hash over real output) is unverified until the step 2 fixtures are generated from real `analysts filing pending` output.
Not checked: the DataFeeder `asof` and split behaviour for every case the simulator needs; Cboe coverage for the user's list; EDGAR backfill; EventHub's kinds CLI as it is built today (design doc read only) (its design doc now states that subject is optional on every kind; subject-less kinds are registered unfiltered);
that the Operator's Claude Code permission setup can leave `report-*`, `decide`, `filing ingest` and `void` unlisted while allowing read commands (to be tested when the Operator exists); that Analysts' `last_close`, `pct` and `max_holding_days` have the meanings assumed here; the simulator's reading of the condition vocabulary and the success-rule label (my interpretation, section 6a and 7).
The Analyst, Counsel and Operator are themselves only partly built (Analysts: store, CLI and MCP built; Counsel runner, Operator front end and waker not). The agentic_trading repo was not consulted.

## 14. Reconciliation with the built Analysts (2026-11-10): every mismatch and how it was resolved

Rule applied: adapt the Registrar to the Analysts format unless a Registrar rule breaks (then the rule wins and the difference is handled at ingest).

| # | Registrar design had | Analysts built | Resolution |
|---|---|---|---|
| M1 | One hand-composed bundle per thesis (`thesis file --bundle`: thesis, plan, evidence, verdicts together) | A per-event outbox: `frozen_thesis`, `counsel_verdict`, `lifecycle` rows, exported by `filing pending` as `{"envelope": {...}, "pending": [...]}` (envelope added later), receipts by `filing confirm` | Registrar ingests the outbox rows as printed; `thesis file` replaced by `filing ingest`; receipts file closes the loop (3a) |
| M2 | One `theses` row per idea, `supersedes` links | One `thesis_id` with versions; every frozen version is filed | `lineages` + `thesis_versions`; one sim order per version; counted once per lineage (6a) |
| M3 | Plan: `entry_condition` `market_next_open`/`limit_at`, `exit_condition`, stop/target `{price\|pct, value}`, `plan_rationale`, exit required, `max_holding_days` in sessions | `entry` 1-3 conditions (touch/close/pct types), `exit` optional, stop/target conditions, `entry_window_sessions`, `max_holding_days` in calendar days, no market entry, no plan rationale | Adopted Analysts' vocabulary; simulator semantics defined (7); market-next-open entry dropped; time barrier in calendar days; `exit` optional |
| M4 | Label from `rules` windows (1/5/20/60) and a barrier round trip | The thesis carries a numeric `success {metric, threshold_pct, window_sessions}` | Label = the thesis's own success rule from the simulated entry; round-trip result stored separately; tracking points include `horizon_sessions` and the window (6a) |
| M5 | Verdict values `approve/reject/changes_required`, `round`, `plan_hash`, no model | `approve/reject/require_changes`, `concerns[]`, `reasoning`, `model`, `vendor`, `version`, `content_hash`, no round | Adopted names and fields; `round` derived by order; `plan_hash` replaced by `content_hash` (the whole frozen content) |
| M6 | Thesis fields `author`, `kind`, `rationale`, `filed_at`, `plan_ref_price`, `supersedes` | No `author`, no `kind`, `frozen_at`, no price reference, no supersedes; new `origin`, `instrument`, `claim`, `invalidation`, `risks`, `confidence`, `edge_assessment`, `trigger`, `lens`, `sample`, `memory_claims`, `data_quality`, `as_of`, `success` | Added the new fields; `author` replaced by `origin`; `kind` dropped (group by `trigger_kind` etc.; edge hypothesis still open); `filed_at` = `frozen_at` (plus `client_received_at`); `plan_ref_price` computed by `simulate` from `as_of` |
| M7 | Evidence composed by the Registrar with numbers (`summary_json`), `ingest_time`; "no outside text in evidence rows" | Evidence items `{source, ref, known_at, what, quote?, time_estimated?}`, refs only; `quote` is untrusted news text | `quote` never stored in the database (kept only in the archived bundle; hash verified before stripping); `what` stored as `llm_authored`; `known_at` replaces `ingest_time`; numeric snapshot remains OPEN (Q8) |
| M8 | User stance `taken|declined|shelved`, one per thesis | Lifecycle states incl. `shelved` (round limit), `presented_to_user`, `user_accepted` ("will act"), `user_declined`, `expired`, filed as `lifecycle` rows | Both kept: filed lifecycle rows are Analysts' facts; `decide` is the user's own stance with value `set_aside` instead of `shelved` (name collision); `accepted` is not `taken`; `missing` flags accepted/taken lineages with no real order |
| M9 | Every filed row belongs to a filed thesis | `withdrawn` from `draft`/`revising` is queued as `lifecycle` although that version was never frozen or filed | Applied as `version_filed = false`, attached to the lineage or kept `unattached`; creates no lineage or sim order (3a, step 5) |
| M10 | Idempotent by thesis id | Payloads carry a local integer thesis id and outbox id; no actor names (final: roles only). Now built: envelope `analysts-outbox/1` with `instance_id` (new per recreated db), `count`, `first_id`, `last_id`, `bundle_sha256` over the rows | Accept the envelope with Analysts' names; refuse an unknown format; verify count/first_id/last_id and recompute `bundle_sha256`, refusing the bundle on any mismatch; key `(instance_id, outbox id)` (the instance id is always the source; there is no `--source` override, user decision 2026-11-10); `row_hash`, bundle file archived by SHA-256, `conflict` on a changed replay; a recreated db has a new instance id so ids cannot collide |
| M11 | Verdict refused once the simulated entry has a fill | Outbox accumulates; verdicts can reach the Registrar late; refusing would drop dissent | Stored always; compared by timestamps; `after_outcome` flag and exclusion from Counsel grading; late-filing flag (G1) |
| M12 | Receipt not designed | Receipt = `registrar_ref` text up to 100 chars per outbox row, once only | `rg1:<instance_id>:<id>:<12 hex>` (Analysts refuses any other form); receipts file `source` = instance id (`analysts filing confirm --receipts-file`, all-or-none); only applied/duplicate rows are receipted; held/refused stay pending; no automatic pruning on either side |
| M13 | `content_hash` over thesis, plan and evidence (Registrar-computed) | `content_hash` = SHA-256 of canonical JSON of the whole content, bound to Counsel's verdict | Verified and stored as is; `row_hash` added for the filing row |
| M14 | Real orders link by `--thesis ID` (Registrar thesis id) | Thesis identity is a lineage with versions | `--thesis REF` (lineage) with optional `--version`, default the approved/presented version; the row stores `version_id` and relied hash |
| M15 | `benchmark` map in `rules`, default SPY | `benchmark` per thesis | Per-thesis benchmark; the map is dropped |
| M16 | Open ambiguity | `pct_move_* from last_close`, `pct` unit, `max_holding_days` unit not fully pinned | Assumed: last close at or before `as_of`; percent; calendar days; listed in 12 and 13 |
| M17 | n/a | Analysts doc still lists "count once or per version?" (Q6, its default files each version) and "pruning after receipts" (Q7) as open | Answered by the user's decisions D11, D12 here; Analysts files each version as before and the Registrar rolls up (the Analysts doc should be updated by its own agent; not rechecked after its envelope change) |

## 15. Amendment 2026-11-18: S4 built (filing ingest and the live shadow tracker, PostgreSQL)

Code wins over the text above where they differ. What was built (migration `0004_filing_tracking.sql`; modules `registrar.bundle|filing|rules|track|lineage|prices`, CLI, doctor):

- **`registrar filing ingest --from PATH [--receipts-out PATH]`**: PATH is a bundle file or a directory of `*.json` bundles (each ingested on its own; a refused bundle does not stop the others, exit 1). `--source` does not exist (usage error, exit 2). Each run writes a `job_runs` row (`filing_ingest`).
- **Whole-bundle refusal covers every tamper, not only the envelope:** a hash mismatch, a `conflict`, an origin change, `analysis_request`, look-ahead, a verdict or lifecycle hash that differs from the filed version, a `frozen_at` after the Registrar's clock: the whole bundle is one database transaction that is rolled back, nothing is archived (this replaces the per-row `refused` of 3a; the receipts file therefore always has `refused: []`). `held` (verdict whose version is not filed yet) stays per row.
- **A held verdict is applied by a `filing_events` row, never an update**; it stays held until released by a logged human action (`registrar gate release`, migration 0021; since 0022 only the `registrar_release` role can insert `filing_releases` and `filing_events`, `registrar_app` cannot), and is then receipted at the next ingest of its row. A claimed `frozen_at` or verdict `at` later than the database clock (`clock_timestamp()`) is refused at ingest (the process clock is also checked; the earlier of the two applies).
- **Tables (all append-only by privilege and trigger):** `filing_events`, `rules`, `lineages`, `thesis_versions`, `evidence` (no quote column; `CHECK` constraints on `filings.payload` and `thesis_versions.content_json` refuse any `evidence[*].quote`), `counsel_verdicts`, `lifecycle`, `sim_orders` (one per version, no mutable state: the state is derived from `tracking`), `plan_refs`, `tracking`, `outcomes`; `filings` gained `kind, source_thesis_id, row_hash, row_at, client_received_at, status, reason`. `registrar_ref` is computed (`rg1:<instance>:<id>:<row_hash[:12]>`), not stored.
- **Views (read time, nothing stored):** `lineage_rep` (the representative version and its basis: `approved`, `final_verdict`, `no_verdict_withdrawn`, `pending_counsel` = not counted), `current_tracking`, `current_outcomes`, `counted_outcomes` (one outcome per counted lineage, origin included), `verdict_timing`.
- **`registrar track`** simulates every filed version with `labelling` and writes a `tracking` row only when the result differs from the previous one (the hash excludes `bars_asof`), so a rerun on newer or revised bars adds a row and nothing is overwritten; every row stamps `adjustment` (from the rules) and `bars_asof`. Settled versions (label final and position closed) are skipped unless `--rerun`. A failing price fetch or simulation makes the job `partial` and writes nothing for that version. **`registrar label`** writes `outcomes` from the latest tracking row when its label is final (`hit`, `miss`, `not_triggered`; `no_data` only for a delisted name, because missing bars may only be late).
- **First eligible session** = first session whose 09:30 ET open is not before `frozen_at` (never the same-day past). **Reference price** (`plan_refs`) = last bar whose 16:00 ET close is at or before `as_of`. **Verdict before outcome** (G1): `decision_cutoff` = open of the entry session (conservative: a verdict between that open and an intraday fill counts as after), or the close of the last entry-window session when never triggered; `verdict_timing.before_outcome` is true only for `frozen_at < at < cutoff`, NULL while unknown. Late verdicts are stored and flagged, never dropped.
- **`rules`** (`registrar rules show|add --from FILE`): the user's politics, required keys `slippage_bps, commission_per_order, notional, track_sessions, adjustment`, optional `min_sample, max_ingest_lag_hours`; no default exists in code, nothing is seeded. Rule version string for `labelling` is `r<N>`.
- **Prices:** an injectable `PriceSource` (`registrar.prices`; contract in its docstring). The DataFeeder REST client and its token handling are NOT built; `registrar track` without an injected source fails with a clear message.
- **Doctor** adds: every version has exactly one sim order (FAIL), no evidence quote stored (FAIL), bundle archives present (WARN when missing from this home), lineage counts, held filings (WARN), unattached lifecycle rows, rules present (WARN).
- Fixtures: `tests/registrar/fixtures/analysts_bundle_full.json` is real `AnalystStore.pending_bundle()` output (regenerate with `tests/registrar/fixtures/generate_fixtures.py` run under the Analysts venv; it only reads that repo and writes to a temp home).

Not built in S4 (still open): `decide`, real-order reporting, `missing`, reports, export, the drift test against Analysts' source text, EventHub publishing, REST.

## 15b. Amendment 2026-11-18: S5 built (`track_record`, read-only)

Module `registrar.track_record`, CLI `registrar track-record [--origin analyst|user|earnings_filter] [--instance ID] [--subject S] [--rule-version N] [--replay-mode live_forward|historic_approx] [--predictor ID] [--min-sample N]` (JSON on stdout). No migration (the existing views are enough).
- **Read-only by construction:** connects only with `REGISTRAR_RO_DSN` and refuses any connection whose `current_user` is not `registrar_ro`; the session is opened with `default_transaction_read_only=on`; the module contains SELECT statements only (a test parses it). Tests prove `registrar_ro` fails INSERT/UPDATE/DELETE/TRUNCATE/DDL on both schemas.
- **Output per cohort:** `n_lineages` (live: one representative version per lineage via `counted_outcomes`; replay: one row per symbol and event day, highest run), `hit`/`miss`/`n_graded`, `hit_rate` with a Wilson interval, `expectancy_pct`, `excess_vs_benchmark` (live: mean of `metric_value` over graded lineages whose success metric is `excess_return`; replay: not stored, so `n/a`), `excess_vs_base_rate` (replay: against `null_random` on the same event dates; live: `n/a`, no live base-rate cohort exists), `rule_version`, `replay_mode`, `quality` (live: representative basis counts, adjustment labels, late-filed and data-quality-flag counts, latest `bars_asof`; replay: data_quality counts), and the string `labelled input, not an instruction` on the result and on every cohort. `pending_counsel_lineages` is listed beside, not counted.
- **Modes never merged:** `live_forward` cohorts are grouped by (rule_version, origin); `historic_approx` cohorts by (predictor, version, source, params) and carry a label on every row. Replay cohorts are returned only when no `--origin/--instance/--rule-version` filter is given (those are live-record concepts).
- **Suppression:** `min_sample` is a key of the rules row (latest, or `--rule-version`); without it the call refuses (no default). `--min-sample` may only be stricter than the rules' own value. Below it a cohort shows counts only.
- **Sealed holdout invisible:** replay rows whose event, data, entry or exit date is on or after the holdout start are always dropped, even when `predictor holdout open` was run for that predictor version (opening is for the owner, not for readers of the record); neither the window nor the count of withheld rows is returned.
- The Wilson and holdout arithmetic are pure copies of `predictor.report` (registrar never imports predictor). Not built: REST/MCP exposure (the Analysts contract keeps `track_record` as PLANNED until a read API exists; the repo has no MCP precedent yet, so only library and CLI).


## 16. Amendment 2026-11-18: S6 built (go-live gate, provenance at ingest)

Code wins over the text above where they differ. Migration `0006_gate_provenance.sql` (tables `gate`, `gate_attestations`, `version_provenance`, all append-only by privilege and trigger; `gate.created_at` is set by a server trigger). The full account of the gate, its arithmetic and the rule "gate recorded before the first outcome it evaluates" is in `plan_postgres_predictor_eval.md` section 15.

**Provenance and the Analysts format (mismatch, recorded here).** The plan asks for model, vendor, prompt version, Lens name and version and predictor code hash on every thesis. A `frozen_thesis` in `analysts-outbox/1` carries, of these, only `content.lens {name, version}` (optional; the Analyst records it only when a Lens file is set). Its `content` key set is closed, so there is no analyst model, analyst vendor or prompt version, and predictor output never travels in this format. The Counsel `model` and `vendor` ARE on the verdict row and `check_verdict` already refuses them empty, but a verdict is a separate row that may arrive later, so it cannot be a condition for filing the thesis. Nothing was invented. Enforcement is the stored rule `provenance_required` (`registrar rules add`; one key per origin (`analyst`, `user`, `earnings_filter`), each a list of `lens_name, lens_version, analyst_model, analyst_vendor, prompt_version, predictor_code_hash`), with no default: without it a frozen thesis is refused, and `{"analyst": [], "user": [], "earnings_filter": []}` is the explicit, recorded way to require nothing (older two-key rows: section 18). Requiring a field the format cannot carry refuses every thesis of that origin (the message names the gap). To enforce the full list, Analysts must first add those fields to the frozen content (a change on its side, not made).

**Existing S4 tests** now state the provenance rule explicitly (`s4_helpers.add_rules`, enforcement off); there is no silent default anywhere.

## 17. Amendment 2026-11-21: optional content keys, nightly script, real fills, weekly report

Code wins over the text above where they differ.
- **Content keys `recommendation` and `earnings`** (section 3a table) are accepted, optional, validated in `bundle.check_frozen`; old bundles validate unchanged and their hashes are untouched (the hash is always over the content as sent).
- **`scripts/nightly.sh`** runs pending, ingest, confirm, track, label (usage.md 3.4). This answers, by the person's choice of running it from cron, the open item "whether `filing ingest` should ever run from cron"; the script itself sets no schedule.
- **Real fills** (migration `0024_real_fills.sql`): `real_fills` (lineage, version relied on and its hash, kind entry|exit, side buy|sell, quantity and price numeric(18,6), filled_at, fees, broker, note, OS user, argv) and `real_fill_voids` (void by append, one per fill, reason required), view `active_real_fills`; append-only by privilege and trigger; a trigger checks that the version belongs to the lineage with that hash. CLI `registrar order report|void|list` (usage.md 3.5). This is a first slice of section 5: the `real_orders`/`real_status`/`real_notes`/`real_exits` tables, `--user-said` audit, the Operator path, `missing` and `report compare` are still not built. Deviation from section 4: a void is refused without a terminal (stdin), but there is no separate audit table; the fill row carries the OS user and the command.
- **`registrar report weekly`** (module `registrar.weekly`, read-only like `track_record`; usage.md 3.6). No migration.

## 18. Amendment 2026-11-27: third origin `earnings_filter`

Code wins over the text above where they differ. User decision 2026-11-27: a pick of the earnings filter that the user sends for review is its own origin, `earnings_filter`, graded apart from `user` and `analyst`. The label is set on the Analysts side; the Registrar only checks and stores it.
- **Same rules as the other origins:** no extra source or content requirement; fixed for the lineage; every version shadow-tracked; counted once; its own `track-record` cohort and filter, its own line in the weekly counts.
- **Migration `0026_earnings_filter_origin.sql`** replaces the CHECK `lineages_origin_check` with the three values. No row is touched. One list in code, `bundle.ORIGINS`.
- **Gate:** the scope is the user's stored row. A scope of `["analyst"]` (the shipped example and the user's profile) does not count filter picks.
- **Rules rows.** `rules add` requires `provenance_required`, when present, to hold exactly the three keys. A row recorded earlier with `analyst` and `user` only stays readable: `track`, `label`, `track-record`, `gate check` and ingest of `analyst` and `user` theses behave as before under it.
- **A filter pick under such a row is refused**, and with it the WHOLE bundle (the usual one-transaction rule): nothing is stored or archived and no receipt is issued, so the rows stay pending in Analysts. The message says to add a rules row with `earnings_filter`; the same bundle then ingests. Until then every other thesis, verdict and lifecycle row that travels in a bundle with the pick waits too, and a thesis filed after its decision cutoff is not `live_forward`.
- **A new rules row is a new rule version:** `track` and `label` use the latest one by default, so they simulate and grade every filed version again under it (new rows beside the old ones), and `track-record` without `--rule-version` shows cohorts per rule version.
