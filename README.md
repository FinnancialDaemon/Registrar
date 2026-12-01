# Registrar

Append-only journal of trading theses and the evidence behind them, with deterministic outcome labelling against a benchmark.
*File the thesis, freeze the evidence, grade it later.*

**Status 2026-11-18: S0-S6 built and reviewed (PostgreSQL, `labelling`, Predictor replay/walk-forward/report, filing ingest, shadow tracker, track record, go-live gate); 416 tests pass. S7 (first real two-vendor LLM run) is not done and nothing has run on real data yet.** How to use it and how to get an advantage from it: [`docs/usage.md`](docs/usage.md). Design: [`docs/registrar.md`](docs/registrar.md) and [`docs/plan_postgres_predictor_eval.md`](docs/plan_postgres_predictor_eval.md).

## Quickstart

```
# once: roles and database (as a Postgres superuser), then DSNs in env or ~/.registrar/secrets/db.env
sudo -u postgres psql -X -d postgres -v dbname=registrar -v set_password=1 -f scripts/create_pg_role.sql
registrar migrate && registrar doctor

# research on history (copy and edit examples/*.json and examples/universe_example.txt)
predictor replay --predictor null_random --config my.json --universe my.txt --from 2022-01-03 --to 2024-12-31
predictor replay --predictor rule_v0     --config my.json --universe my.txt --from 2022-01-03 --to 2024-12-31
predictor report --config my.json
```

The live path (`registrar filing ingest`, `track`, `label`, `track-record`, `gate set|check`) is in `docs/usage.md`.

Registrar is a standalone service that keeps an honest record of trading theses for a prediction and analysis system. When a thesis is filed it stores the ticker, the time, the rationale,
a structured plan (entry, exit, stop, target, time limit), Counsel's verdict, the benchmark and a snapshot of the evidence available at that moment. Entries are append-only.
Theses arrive from the Analysts outbox as bundle files (the Registrar never opens the Analysts database). Every filed version is shadow-tracked automatically as a simulated order, whatever Counsel or you decide, hit rates count each thesis once, your own ideas, the Analyst's and the earnings-filter picks you send for review are compared (by origin), and a deterministic job grades realized prices point-in-time, so results never depend on an LLM's memory.
You place real orders by hand at the broker and report them (fills, status, fees, deviations, exit reason), through the Operator under your approval or the CLI; the Registrar then compares, per thesis, the simulated and your real result.
It exists to answer with clean, forward-tested data: which signals, analysts and Counsel verdicts work, and whether your execution helped or hurt. It makes no predictions, places no orders and decides nothing.

Part of the FinnancialDaemon system, next to
[DataFeeder](https://github.com/FinnancialDaemon/DataFeeder) (prices),
[NewsFeeder](https://github.com/FinnancialDaemon/NewsFeeder) (news),
[EventHub](https://github.com/FinnancialDaemon/EventHub) (events and push) and
[InfraSetup](https://github.com/FinnancialDaemon/InfraSetup) (installer).
