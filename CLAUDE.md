# Registrar

Standalone journal of trading theses: stores each thesis with a frozen, point-in-time evidence snapshot, then labels the outcome with a
deterministic job. **Status: design draft only; no code yet.** Read `docs/registrar.md` first; if the doc and the code disagree, the code wins and the doc gets fixed.

Siblings (own repos, same conventions): DataFeeder (prices, 8703), NewsFeeder (news, 8701), EventHub (events, 8704), InfraSetup, all under
`~/FinnancialDaemon/`. The trading system is `~/agentic_trading`. Registrar reads prices and news over REST with its own tokens and never imports them.

## Rules (do not weaken without asking)
- **Not an agent, no LLM in the storing or labelling path.** Labels are reproducible from prices and a rule version.
- **Append-only:** theses and evidence are never edited or deleted; corrections are new rows.
- **Point-in-time only:** the evidence snapshot and the labeller read `ingest_time <= t`; never anything stored later.
- **No outside text** in evidence rows: ids, URLs, numbers and times only.
- **Decides nothing:** no predictions of its own, no route to the trading engine, no orders.
- **Mechanism vs politics:** labelling rules (windows, benchmark, barriers) are the user's, stored in its database; shipped examples are labelled "example, not a recommendation".
- Secrets stay outside the repo; dependencies pinned, ask before adding one; every change ships with tests (no network).

## Environment
Python 3.12, always in `.venv`. Data lives outside the repo: `REGISTRAR_HOME` (default `~/.registrar`).

## Working style
Short, decision-oriented answers with a recommended option; say what was not verified. Do not commit or push unless asked.
