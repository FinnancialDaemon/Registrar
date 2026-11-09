# Registrar: design draft (2026-11-09)

Status: **draft, nothing built; shape and scope decided 2026-11-09 (section 6).** Names and shape agreed in conversation on 2026-11-09; the open decisions below are not decided.
Origin: the "thesis journal" idea of the 2026-11-08 planning session (`~/agentic_trading/summaries/2026-11-08_analyst_predictions_planning.md`).
"Registrar" was chosen over TrackRecord, Logbook, Scorekeeper, Chronicle and Docket: it records and certifies, never alters, and decides nothing.

## 1. Purpose

Build an honest record of whether predictions work, and clean data to train a model later. Each time the Analyst (or the user) forms a
thesis, such as "NVDA likely outperforms SOXX over 20 days", Registrar stores the thesis, a snapshot of the evidence available at that moment,
the horizon and the benchmark. A labelling job later records what actually happened. Over months this answers:
1. which signals and alerts have predictive value;
2. how good the Analyst is, measured against a benchmark rather than by how convincing a report sounds;
3. what a model can learn (the training set for the user's simulation idea: event DB, thesis, mark event, label outcome, build a model).

## 2. What it is, and what it is not

- **Not an agent.** It is a store plus deterministic jobs. No LLM in the storing or labelling path (same rule as the feeders' collectors): the
  same prices and the same rule always give the same label, and an LLM's memory of past events cannot contaminate the labels.
- **Append-only.** A thesis is never edited after filing; a change is a new row that refers to the old one. An outcome is written once per
  labelling rule version.
- **Point-in-time.** The evidence snapshot holds only what was known when the thesis was filed (`ingest_time <= filed_at`), never `fetched_at` tricks,
  and outcomes read prices with the DataFeeder's `asof` support so revised or later-stored bars cannot leak in.
- **No predictions, no orders, no decisions.** It makes no thesis of its own and has no route to the engine.
- **Mechanism vs politics.** The labelling rules (return window, benchmark, barriers) are the user's choices stored in its database; shipped
  examples are labelled "example, not a recommendation".

## 3. Data (sketch)

```
theses(id, filed_at, author, subject, direction, horizon, benchmark, rationale, evidence_ref, supersedes)
evidence(id, thesis_id, source, ref, event_time, ingest_time, summary_json)        -- the frozen snapshot, ids/URLs/numbers, no outside text
outcomes(id, thesis_id, rule_version, labelled_at, window_start, window_end, ret, bench_ret, mfe, mae, label)
rules(version, params_json, created_at)                                             -- the user's labelling politics
```
Overlap to reconcile before building: `~/agentic_trading/summaries/2026-11-05_prediction_priority.md` already plans a **shadow tracker** (simulated entry at
next open plus slippage, 60-session tracking, returns at 1/5/20/60 days, MFE/MAE, stop/target/time barrier), event research and a predictor. Registrar is that
tracker plus the evidence snapshot. Do not build a second tracker: decide which one remains.

## 4. Who uses it

- **Analyst:** files theses (write-only tool) and reads past results for context.
- **Counsel:** reads a thesis and its evidence snapshot to give a second opinion.
- **Operator:** reads outcomes to report to the user.
- **The user:** reads scorecards; sets the labelling rules.
- **EventHub:** Registrar registers its own event kinds (for example `thesis_filed`, `outcome_labelled`) and publishes them, so the waker and other
  consumers can react. See `~/FinnancialDaemon/EventHub/docs/eventhub.md`.

## 5. Shape (recommendation, not decided)

Decided: start minimal: a library plus CLI, with a SQLite database and the labelling job run from crontab (or by an EventHub `message`). Add a REST layer
(tokens as in the feeders) when the Analyst needs to file theses through a tool. No port is assigned until then.

## 6. Decisions (interview 2026-11-09) and what stays open

Decided:
1. **Shape:** minimal first: library + CLI + SQLite + labelling job run from crontab or an EventHub `message`. A REST layer with tokens (as in the feeders) comes when the Analyst needs a tool. No port yet.
2. **Shadow tracker:** Registrar replaces it. It is the tracker of the 2026-11-05 plan plus the evidence snapshot, so `agentic_trading` keeps only a client. Do not build a second tracker.
3. **First edge to test:** swing, days to weeks (horizons of about 5-20 sessions), benchmark SPY or the sector ETF. Works with the daily bars already available.
4. **Instruments:** US stocks and ETFs only. Index futures wait (no usable history; decision 4b).
5. **News history:** grow our own (keep collecting now, forward-test theses); an EDGAR filings backfill is to be checked. No paid archive for now.
6. **Data quality (decision 4b):** stay on delayed data. Research grade, weekly/monthly horizons; revisit when theses show an edge worth acting on.

Still open:
- The exact edge hypothesis (what makes a swing thesis, the precise horizon and benchmark per thesis kind).
- Which tickers or groups (a list from the user).
- Guards to design in: look-ahead (`published_at` vs `fetched_at`), revised prices, survivorship, vague success labels, small samples, LLM memory of past events (only forward testing is clean).

## 7. Not verified
Nothing here has run. Not checked: DataFeeder `asof` behaviour for every case the labeller needs, Cboe coverage for the user's list, EDGAR backfill.
