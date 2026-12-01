# Registrar

**Amended 2026-11-17 (read `docs/plan_postgres_predictor_eval.md`): storage is PostgreSQL (schemas `registrar` = permanent append-only record, `predictor` = rebuildable replay and research), this repo also holds the Predictor (a deterministic batch job, never an LLM, replay never counted in the live record) and a pure `labelling` library; `registrar` never imports `predictor`; the build order is the thin slice S0-S7 of that page.** Wherever the text below says SQLite, read PostgreSQL.

Standalone CLI/library (SQLite, cron-friendly) for a PREDICTION AND ANALYSIS system: it journals trading theses (a thesis = a lineage of filed versions, each with plan, Counsel's verdicts and frozen point-in-time evidence references, and an `origin` analyst|user|earnings_filter), shadow-tracks EVERY filed version as a SIMULATED order,
registers REAL orders as the user reports them (the user trades by hand at the broker), compares the two, and grades outcomes deterministically. **Status 2026-11-18: S0-S6 built and reviewed (416 tests pass); S7 (the first real two-vendor LLM run, scored against `rule_v0`) is not done, and nothing has run on real data yet. Not built: the full real-order design (2026-11-21: only real fills, `registrar order report|void|list`, migration 0024), reports other than `predictor report`, `track-record` and `report weekly`, REST/MCP. Nightly hand-off: `scripts/nightly.sh`.** How to use it: `docs/usage.md`. Read `docs/registrar.md` and `docs/plan_postgres_predictor_eval.md` first; if the doc and the code disagree, the code wins and the doc gets fixed.

Siblings (own repos, same conventions): DataFeeder (prices, 8703), NewsFeeder (news, 8701), EventHub (events, 8704), InfraSetup, all under
`~/FinnancialDaemon/`. Registrar reads prices and news over REST with its own tokens and never imports them. The trading system `~/agentic_trading` is out of scope: no import, no changes there.

## Rules (do not weaken without asking)
- **Not an agent, no LLM in the storing or labelling path.** Labels are reproducible from prices and a rule version.
- **Append-only:** theses, versions and evidence are never edited or deleted; corrections are new rows.
- **Point-in-time only:** the evidence snapshot and the labeller read `ingest_time <= t`; never anything stored later.
- **No outside text** in evidence rows: ids, URLs, numbers and times only; evidence `quote` fields from a bundle are never stored in the database (only in the archived bundle file); model-authored text is labelled and never scored.
- **Decides nothing, executes nothing:** no predictions of its own, no route to any broker or engine. Real orders are executed BY HAND by the user and only REGISTERED here as reported (placed, filled, partial, cancelled, not executed, expired). No ledger import; it returns only when automation arrives (future, nothing built).
- **Every thesis is shadow-tracked automatically** as a simulated order, whatever Counsel or the user decide (approved, rejected, declined, shelved); no agent chooses what is tracked. Each real order links to a thesis by an explicit `--thesis` id given by the user.
- **No agent has a free write path:** Analyst and Counsel read only; the Operator writes only through `registrar filing ingest`/`decide`/`report-*` under the user's approval (exact command shown, never allowlisted), audited with the user's quoted words; the user may run the same commands in the CLI. Corrections are voids by append (`void`, user only, TTY). No REST/MCP write route.
- **The Registrar is the permanent record; `analysts.db` is a working copy.** Frozen versions, Counsel's verdicts and lifecycle moves arrive from the Analysts outbox as a bundle file (`analysts filing pending`) read by `registrar filing ingest` (envelope `analysts-outbox/1` verified: format, count, first/last id, `bundle_sha256`; the envelope's instance id is always the source key, no `--source` option): idempotent by `(instance_id, outbox id)`, hash-checked (`content_hash` recomputed; the optional `analyst_identity` stamp lives OUTSIDE it, migration 0025, `track-record --by-analyst-version`), append-only, with receipts returned for `analysts filing confirm`. **The Registrar never opens `analysts.db`.** Verdict-before-outcome is checked by timestamps. Format: `docs/registrar.md` section 3a; mismatches with Analysts: section 14.
- **Count each thesis once:** hit rates and execution aggregates use one version per lineage (the latest Counsel-approved, else the final disputed/shelved one), because counting every version would multiply one idea and inflate n. Shadow tracking still runs per filed version; per-version data is kept for analysing Counsel rounds and labelled "not counted". `origin` (analyst|user|earnings_filter: a filter pick the user sent for review, graded apart; docs/registrar.md section 18) is a filter and a grouping everywhere; `report by-origin` compares hit rates and execution. User ideas the Analyst found weak are filed and tracked like any other.
- **Analysis requests are reports, not theses:** never filed, never graded (a filed thesis with trigger `analysis_request` is refused).
- **Pruning is manual only:** no prune command, no retention job, nothing deleted automatically in the Registrar or in the Analysts working copy (which the user prunes by hand only after receipts).
- **Mechanism vs politics:** labelling rules (windows, benchmark, barriers) are the user's, stored in its database; shipped examples are labelled "example, not a recommendation".
- Secrets stay outside the repo; dependencies pinned, ask before adding one; every change ships with tests (no network).

## Environment
Python 3.12, always in `.venv`. Data lives outside the repo: `REGISTRAR_HOME` (default `~/.registrar`).

## Working style
Short, decision-oriented answers with a recommended option; say what was not verified. Do not commit or push unless asked.
