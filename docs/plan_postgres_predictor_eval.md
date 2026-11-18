# Addendum 2026-11-17: Postgres, the Predictor, evaluation, go-live gate and the first slice

Status: **design, nothing built.** It amends `registrar.md` where stated in section 11 and otherwise adds to it. If this page and the code disagree, the code wins and the page gets fixed.
Origin: the user's decisions of 2026-11-17 and the critique that followed (written in the session; the points are numbered C1-C9 below).

## 0. Decisions (user, 2026-11-17)

- **P1.** The main database is PostgreSQL. The Registrar uses it (supersedes the SQLite statements in `registrar.md` sections 2 and 5).
- **P2.** The Predictor and the Registrar share one repo (`~/FinnancialDaemon/Registrar`), as two packages.
- **P3.** Counsel in `agentic_trading` is deprecated. Counsel, Analyst and Operator live in `~/FinnancialDaemon/Analysts`; Predictor and Registrar here. Real trading (execution) is NOT deprecated: it stays frozen until the Predictor and the LLM agents are in operation. See `~/agentic_trading/design_docs/migration_counsel_to_analysts.md`.
- **P4.** Improve everything raised in the critique and put it in the plan (this page).

## 1. Critique, and where this page answers it

| # | Point | Answer in |
|---|---|---|
| C1 | Plumbing ahead of evidence; no edge hypothesis, no ticker list | section 9: a thin vertical slice first (S0-S3) |
| C2 | Baseline the LLMs against a simple predictor; evaluation plan before the first real wake | sections 5, 9 (S6) |
| C3 | Hit rate alone is meaningless: benchmark, base rate, costs | section 5 |
| C4 | Data bias: free delayed data, survivorship, corporate actions, point-in-time membership | section 3 |
| C5 | Overfitting and multiple testing: walk-forward, sealed holdout, trial log | section 4 |
| C6 | Six agent hosts is premature | section 10: contract plus generator, two hosts first |
| C7 | Operational gaps: one Unix user, manual filing transfer, no alerts | section 8 |
| C8 | Go-live gate for real trading, fixed before results | section 7 |
| C9 | Document overhead | section 12 (rule) |

## 2. Layout and storage

```
~/FinnancialDaemon/Registrar
  src/registrar/    the permanent record + grader: filing ingest, shadow tracker, tracking, outcomes, reports, real-order reporting
  src/predictor/    the producer: replay, predictors, trial log, walk-forward, track-record views
  src/labelling/    PURE library: bars + plan + rule version -> simulated fills, excursions, outcome label. No database, no network.
```

- **Dependency rule (a test enforces it):** `registrar` and `predictor` may import `labelling`; `registrar` never imports `predictor`; `labelling` imports neither. The grader must not depend on anything it grades. Neither package imports any other repo; they reach DataFeeder, NewsFeeder and EventHub over REST.
- **One grader:** the same `labelling` code and `rule_version` grade a live shadow trade and a replayed prediction, so their results are comparable.

**PostgreSQL only (no SQLite switcher).** The feeders keep a switcher; here two backends would double the test surface for no benefit. Pure logic (`labelling`, condition parsing, report arithmetic) is tested without any database.

Two schemas, because the data has two different lifetimes:

| Schema | Content | Retention | App role rights |
|---|---|---|---|
| `registrar` | filings, lineages, thesis versions, verdicts, evidence refs, decisions, sim and real orders, tracking, outcomes, audit | permanent, append-only, never pruned by any job | `registrar_app`: `INSERT`, `SELECT` only; no `UPDATE`, `DELETE`, `TRUNCATE` |
| `predictor` | runs, trials, predictions (replay and forward), their outcomes, splits | regenerable research; may be rebuilt or dropped by the user | `predictor_app`: full rights on this schema only; no write on `registrar` |

- Reports and the MCP use `registrar_ro` (`SELECT` on both). Migrations run as an owner role (`registrar_owner`) that no daemon uses. Role scripts follow the feeders' pattern (`scripts/create_pg_role.sql`, run by the DBA, InfraSetup `verify.sh` runs the suite on a `_test` database).
- **Append-only twice:** privilege revoked, plus `BEFORE UPDATE OR DELETE` triggers that raise. A test connects as `registrar_app` and proves both.
- **Types:** `timestamptz` everywhere; `ingest_time timestamptz NOT NULL DEFAULT clock_timestamp()` set by the server, never by the client (the client cannot backdate it); prices and quantities `numeric(18,6)` (the SQLite TEXT decimals in `registrar.md` section 5 go away); JSON columns `jsonb`; corrections stay void-by-append; derived views are plain SQL views (nothing stored, nothing rewritten).
- **Tests that need Postgres are marked and skipped when it is absent** (like the feeders), but the append-only and privilege tests are the safety claim: `verify.sh` must run them, and a skipped run does not count as verified.
- Backups: InfraSetup's `pg_dump` plus manifest; the `registrar` schema has priority. Restore is tested once on a throwaway VM.
- This amends the 2026-11-05/11-16 storage decision for this repo only: the trading system's own stores stay SQLite; Parquet + DuckDB stays for heavy feature research if it is ever needed.

## 3. Point-in-time, replay modes and data bias (C4)

**Two modes, never mixed in one table:**

| `replay_mode` | Meaning | Where it lives | Counts in the live record? |
|---|---|---|---|
| `live_forward` | filed at the real time with true `ingest_time`; graded as time passes | `registrar` schema via the filing format | yes |
| `historic_approx` | produced for an old T from data cut by EVENT time (`ts <= T`); approximate point-in-time | `predictor` schema only | **never**; always shown separately |

- **LLM replay is forbidden as evidence.** A model trained after T knows what followed, so its "thesis at T" is contaminated. The only allowed exception is a flagged `post_cutoff` experiment, where the model's declared knowledge cutoff is earlier than T (the person declares it; code cannot check it).
- **One helper** reads everything the Predictor sees: `pit.bars(symbol, t, mode)` and `pit.news(query, t, mode)`. For `live_forward` it passes `asof=t` to DataFeeder (true `ingest_time <= t`). For `historic_approx` it filters by `ts <= t` and stamps `data_quality = event_time_cut`. No predictor reads the feeders any other way (a test greps for it).
- **Known weaknesses of `historic_approx`, written into every report:** restated bars and some split effects are not reproduced; DataFeeder's `bars_log` is true point-in-time only from its own ingest date; **news history exists only since NewsFeeder started crawling**, so the first version is **price-only** in replay and news is used forward only (an EDGAR or other backfill is a later decision, unchecked).
- **Universe:** membership comes from the user's groups with point-in-time membership (`bin/trading group ...`, migration 13); the replay reads the membership valid at T. Delisted names stay in the history. Where DataFeeder cannot supply a delisted name, the row is `no_data` and counted, never dropped silently.
- **Corporate actions:** the adjustment policy is one stored value (`rules`), stamped on every outcome; a rerun on revised bars is a new row, never an overwrite (`registrar.md` G2).
- **Free delayed data** (about 15 min): fine for daily-bar research; `quality` is stored; it is not execution-grade and the gate (section 7) says so.

## 4. The Predictor (a batch job, C5)

Not an LLM agent, not a daemon: a deterministic library plus a CLI, run by cron or a systemd timer, with an optional read-only server for the track record later.

```
predictor replay --predictor ID --universe GROUP --from D --to D --step N     offline batch, mode historic_approx
predictor run    --predictor ID                                              daily after the close, mode live_forward, files via the filing format
predictor trials list|show                                                   the multiple-testing log
predictor walkforward ...                                                    train/test windows, params chosen on train only
predictor holdout open --reason TEXT                                         the only way to read the sealed holdout; logged
predictor report                                                             the evaluation table of section 5
```

- **Contract:** a predictor is a pure function `predict(evidence_bundle, params) -> [plan-shaped thesis]` using the same plan format as Analysts (so one grader works on both). It is registered with `predictor_id`, `version`, `params_hash` and `code_hash`. Every prediction row stores them plus `event_time`, `ingest_time`, `replay_mode`, the evidence references and the `rule_version` of its outcome.
- **Trial log:** every predictor/parameter combination ever run is a row in `predictor.trials` (what was tried, on which windows, the result). Reports print the NUMBER of trials next to any headline result, so selection among many rules stays visible. Mechanism: the count and a conservative adjustment note. Politics: what counts as enough evidence (the user's, in the gate).
- **Walk-forward:** windows are the user's politics (dates, lengths), stored in `predictor.splits`. Parameters are chosen on the train window and scored on the next one; the score of record is the concatenation of out-of-sample windows.
- **Sealed holdout:** a final window is stored as sealed. Any query that touches it fails unless `holdout open` is run, which logs who, when and why, and may be done once per predictor code hash + params hash (decided 2026-11-18; any code or params change is a new predictor and needs a new sealed window). Walk-forward runs always stay before the seal. The Analyst's read tool never sees it.
- **ML later:** training is an offline job that writes a versioned model file; its hash goes into `code_hash`/`params_hash`. Nothing else changes.
- **First predictors (examples, not recommendations):** `null_random` (random entries on the same dates and universe, the base rate) and `rule_v0` (one plain, explainable rule from the existing `signals` layer, chosen by the user). The user's edge hypothesis decides `rule_v0`; until then it stays a placeholder.

**`predictor report` (S3, built 2026-11-18).** `predictor report --config C [--predictor ID] [--from D] [--to D] [--json] [--out F]` is read-only: it renders the section 5 table from the stored replay output (runs of kind `replay` and the out-of-sample `walkforward_test` runs; train-window runs never enter). Pure arithmetic lives in `predictor/report.py`; politics comes from the config: `report.min_sample` (required, no default), `report.base_rate_predictor` (default `null_random`), optional `report.calibration_bins`, the top-level `benchmark` (an input, fetched through `pit`) and the `rule` cost model (outcomes are already net of it; the report prints it). Per cohort (predictor id, version, source replay|walkforward_oos, replay_mode, params): lineages counted once (a rerun replaces, the highest run id wins), hit rate with Wilson 95%, expectancy per trade, max drawdown of the equal-notional sequence (cumulative sum of net returns by exit date, in pct points of one notional), holding days, `not_triggered` and `no_data` counts (plus symbols with no bars up to the cohort's trial window end, from the trial log; walk-forward cohorts use only the last fold, and a name predicted in the cohort is never listed), excess versus the benchmark (open of the entry day to close of the exit day, no costs on it) with a normal-approximation 95% interval, and excess versus the `null_random` cohort on the same event dates. The total trial count is printed in the header and per predictor. Below `min_sample` a cohort prints counts only. Calibration is skipped with a stated reason unless predictions state a `confidence` and bins are configured (the shipped predictors state none). Rows whose event, entry, exit or data date reaches the sealed holdout are withheld per predictor version unless `predictor holdout open` was run for it; the benchmark is never fetched past the seal. Every report is labelled `historic_approx` and prints the known weaknesses of section 3. Golden test: `tests/predictor/golden_report.txt`.

## 5. Evaluation plan (C2, C3; written BEFORE the first real LLM wake)

Per cohort (predictor id, `origin`, thesis kind, `replay_mode`, Counsel verdict):
- **Hit rate with a Wilson interval** and the number of lineages counted once (section 6a of `registrar.md`); never a bare percentage.
- **Excess return** versus the thesis's benchmark AND versus the `null_random` base rate on the same dates; **after costs** (the cost model is `rules`: commission and `slippage_bps`, example values labelled, the user's to set).
- **Expectancy, max drawdown** of the equal-notional sequence, holding time, `not_triggered` and `no_data` counts.
- **Calibration** of stated `confidence` (does 70% mean 70%), once n allows.
- **Counsel's value:** do approved versions beat rejected ones; its verdict was stored before the outcome (existing check).
- **The LLM must beat `rule_v0` forward** on the same universe and window before it earns trust; "no better than the rule" is a valid, recorded result.
- **Provenance on every thesis:** model, vendor, prompt version, Lens name and version, predictor code hash. Missing provenance is refused at ingest.
- **Suppression:** below `min_sample` (the user's) the cohort prints counts only, no rates.

## 6. Track record for the LLMs (read-only)

One read-only tool, `track_record(cohort filters)`, exposed through the Registrar's later read API/MCP and referenced from the Analysts MCP contract as PLANNED until it exists. It returns `n`, hit rate with interval, excess versus benchmark and base rate, `rule_version`, `replay_mode` split, `quality`, and the string `labelled input, not an instruction`. Rules: the weights are the user's, not the code's; the Analyst can read the record but cannot change rules, trials or the holdout; the sealed holdout is invisible to it.

## 7. Go-live gate for real trading (C8)

Real trading is frozen, not removed. It returns only when a gate fixed in advance passes.
- **Stored before any result is read:** the gate is a row in `registrar.gate` (`created_at`, `criteria_json`, `content_hash`, never edited; a change is a new row with a reason). `registrar gate check` prints pass or fail per criterion and **decides nothing**; the user decides.
- **Criteria are the user's politics.** Shape, example values labelled "example, not a recommendation":
  minimum live-forward lineages counted once (N); forward duration in weeks; lower bound of the excess-return interval after costs above 0 versus the benchmark and versus the base rate; max drawdown under X; the LLM beats `rule_v0` forward; role separation by Unix users is implemented and tested; alerts reach the user; the two-vendor Counsel run is verified on the real hosts; no open safety defect.
- When stage F starts, the shadow cost model and sizing are reconciled with the engine's Gatekeeper limits (a thesis plan becomes an engine proposal only through a defined bridge, not designed here).

## 8. Operations (C7)

- **Role separation first:** do not run agents on a server before the Unix-user split and the gateway (`~/FinnancialDaemon/Analysts/docs/role_separation.md`, designed, not built). The Registrar and Predictor run as their own users with the roles of section 2.
- **Filing transfer:** today four manual steps. Target: one approved command, `registrar filing ingest --from DIR` (still never opening `analysts.db`, still envelope-checked); whether a timer may run it is the user's open question from `registrar.md`.
- **Alerts:** `job_runs` table plus `doctor`; failures and expiring tokens publish an EventHub event of a registered kind; the delivery channel (mail, push) is open. The waker may wake nothing on these.
- **Jobs:** `predictor run`, `registrar simulate/track/label` run from cron and write `job_runs`; a failed job never changes data it did not write.

## 9. Build order: a thin vertical slice first (C1)

Subagents, one per component, **failing tests first**, offline except the marked Postgres tests. Acceptance of S0-S3 together: **one command turns history into a graded report**, with the base-rate comparison.

| Step | Build | Acceptance |
|---|---|---|
| S0 | Skeleton: config, clock, migrations, both schemas, roles, append-only privilege and triggers, `job_runs`, doctor | privilege and trigger tests pass as `registrar_app` on a `_test` DB; migrations idempotent; layering test (section 2) |
| S1 | `labelling` library (the simulator and labeller of `registrar.md` sections 6a-7, pure) | hand-computed golden cases: every condition type, gap, stop-before-target, short side, time barrier, split mid-window, delisted name, `not_triggered`, `no_data` |
| S2 | Predictor replay: `pit` helper, `null_random` and `rule_v0` (price-only, the user's ticker list), trial log, walk-forward, sealed holdout | replay of a fixed fixture is byte-identical on rerun; holdout refuses without `open`; trial count printed |
| S3 | `predictor report`: the evaluation table of section 5 on replay output | golden report; null-predictor comparison; suppression below `min_sample` |
| S4 | `registrar` filing ingest and the live shadow tracker (`registrar.md` steps 1-3, 5-6 re-targeted to Postgres) | fixtures from real `analysts filing pending` output; tamper cases refuse the whole bundle |
| S5 | `track_record` read tool (read-only role, no write route) | test: no write route or tool exists |
| S6 | Evaluation plan finalized, gate recorded, provenance enforced at ingest | `gate check` works; missing provenance refused |
| S7 | First real two-vendor LLM run on a throwaway VM, scored against `rule_v0` | a written result, including "no better" |

Not built before S3 passes: more hosts for the agent interface, the Operator front end, news in replay, the REST/MCP of the Registrar. Mapping from the old `registrar.md` section 11: step 1 -> S0, steps 2-3 -> S4, steps 5-6 -> S1 and S4, step 7 -> S3 and S6, steps 8-9 later.

## 10. Agent interface (C6), after S3

A separate doc in Analysts (`docs/agent_interface.md`): one host-neutral contract (a read-only MCP server, `SKILL.md` files, one `roles/<role>.yaml` per role with powers, allowed commands, skills and vendor), a generator that emits each host's files, a launcher per host (prompt on stdin plus environment, result back only through the CLI), and one conformance probe suite. Support **OpenCode plus one more host** first; add another only when it passes the probes. Host capabilities (MCP, skills, permissions, headless, stdin) of hermes, agy, codex, Claude and meta muse are **not verified** here; a research pass comes first. Host permission files are defence in depth; the real gate is the gateway of section 8.

## 11. What this changes in `registrar.md`

- Section 2: "SQLite database" -> PostgreSQL (schemas `registrar`, `predictor`).
- Section 5: TEXT decimals -> `numeric`; JSON -> `jsonb`; append-only also by revoked privileges; `ingest_time` server-set.
- Section 11: superseded by section 9 here.
- Section 12: decisions D14-D18 added (below).
- New: `predictor` package, `labelling` library, `gate` table, `job_runs`.

**D14** Postgres only. **D15** one repo, two packages plus a pure `labelling` library, `registrar` never imports `predictor`. **D16** replay results live in a rebuildable schema and never in the permanent record; `historic_approx` never counts in the live track record. **D17** no LLM replay as evidence. **D18** the gate is stored before results and decides nothing.

## 12. Process rule (C9)

One summary per session, written at the end; design docs change only by amendment of the section they own; code is the source of truth when it disagrees with a doc.

## 13. Open (the user's; do not fill in)

The edge hypothesis and `rule_v0`; the ticker list or group; the replay date range, walk-forward windows and the sealed holdout dates; costs (commission, slippage) and `min_sample`; the gate's thresholds; the vendor pair and budget; the news backfill source (price-only until decided); whether the filing ingest may run from a timer; the alert channel; whether the Analysts `track_record` call may show `historic_approx` cohorts at all (my default: yes, labelled, never merged with `live_forward`).

## 14. Not verified

Nothing here has run. Not checked: DataFeeder's `asof` behaviour on very old backfilled bars; whether groups point-in-time membership reaches back as far as the replay range; Timescale is not needed at this volume (not measured); the feeders' Postgres role scripts as a template for these roles (read, not run); that `numeric(18,6)` suffices for the instruments used; how many bars the replay reads per run and its runtime.


## 15. Amendment 2026-11-18: S6 built (evaluation plan finalized, gate recorded, provenance enforced at ingest)

Code wins over the text above where they differ. Migration `0006_gate_provenance.sql`; modules `registrar.gate`, `registrar.provenance`; details and the mismatch with the Analysts format in `registrar.md` section 16.

**Section 7 as implemented.** `registrar.gate` (`created_at` stamped by the server, `criteria_json`, `content_hash` verified at read, `reason` required) is append-only by privilege and trigger; a change is a new row with a reason, the latest row is in force. `registrar gate set --from FILE --reason TEXT | show [--all] | attest CRITERION --note TEXT [--revoke] | check [--rule-version N] [--instance ID]`. The code ships no criterion and no threshold; the user's example values appear only in `examples/gate_example.json`, labelled "example, not a recommendation". `gate check` prints one status per criterion (`PASS`, `FAIL`, `INSUFFICIENT DATA`, `ATTESTED`, `NOT ATTESTED`), computes no overall result and its exit code does not reflect the criteria; it exits 1 only when it REFUSES. **Rule:** the gate must be recorded before results are read, so `check` refuses when no gate row exists, or when the gate row's `created_at` is later than the first outcome it evaluates (the earliest `outcomes.ingest_time` among the in-scope counted lineages for the chosen `rule_version`). A later gate row therefore cannot be used to re-read old results: record criteria before the next batch of outcomes.

**Section 5 as implemented (what `gate check` computes, registrar-side only, over stored rows).** Unit = one counted lineage (the representative version, `lineage_rep`), restricted to `scope.origins`. **live_forward** = the representative version's server `ingest_time` (not the unverified `client_received_at`) is not later than its tracking `decision_cutoff`; lineages filed after the cutoff are reported as excluded and counted nowhere. Excess return after costs = the excess over the thesis's benchmark at its success window (tracking point, gross) minus the trade's cost drag (gross minus net, i.e. slippage and commission). The lower bound is `mean - z * sd / sqrt(n)` (normal approximation, `z` and `min_n` are the gate's). Drawdown = the largest fall of the cumulative sum of net per-trade returns, in exit order, in percentage points of one position's notional (equal notional per trade; no capital is assumed). Forward weeks = now minus the first live_forward lineage's `ingest_time`. Not computable from registrar data today, hence `INSUFFICIENT DATA` and never a pass: **excess versus the `null_random` base rate** (replay rows are `historic_approx` only, by a CHECK, and are never merged with live_forward) and **LLM beats `rule_v0` forward** (no forward `rule_v0` rows exist and the filing format has no such origin). Attestation criteria (role separation, alerts, two-vendor run, no open safety defect, or any text) are the user's recorded word in `registrar.gate_attestations`; a new gate row starts with none.

**Provenance (section 5, last bullets) as implemented.** Enforced at ingest by the stored rule `rules.provenance_required` = `{"analyst": [fields], "user": [fields]}`; no default: a frozen thesis is refused (whole bundle) when the latest rules row has no such key (an explicit `[]` pair is allowed and is recorded). The format carries only `lens_name` and `lens_version` for a thesis (plus Counsel's model and vendor on the verdict row, always required non-empty); analyst model, analyst vendor, prompt version and predictor code hash are NOT in `analysts-outbox/1`, so a rule requiring them refuses every thesis of that origin, with a message that says so. Stored in `registrar.version_provenance` (rule version, required fields, fields present).

**Still open (the user's):** the thresholds and scope of the real gate; whether the Analysts format should carry model, vendor and prompt version on the thesis (then `provenance.CARRIED` grows); a forward base-rate and `rule_v0` series (S7).
