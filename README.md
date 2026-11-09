# Registrar

Append-only journal of trading theses and the evidence behind them, with deterministic outcome labelling against a benchmark.
*File the thesis, freeze the evidence, grade it later.*

**Status: design only, nothing built yet.** The draft design is in [`docs/registrar.md`](docs/registrar.md).

Registrar is a standalone service that keeps an honest record of trading theses. When a thesis is filed, by an agent or by you, it
stores the ticker, the time, the rationale, the horizon, the benchmark and a snapshot of the evidence available at that moment.
Entries are append-only. When a thesis's horizon passes, a deterministic job reads realized prices point-in-time and writes the
outcome, so results are reproducible and never depend on an LLM's memory. It exists to answer one question with clean, forward-tested
data: which signals and which analysts actually work? It makes no predictions and places no orders. It does not decide anything.

Part of the FinnancialDaemon system, next to
[DataFeeder](https://github.com/FinnancialDaemon/DataFeeder) (prices),
[NewsFeeder](https://github.com/FinnancialDaemon/NewsFeeder) (news),
[EventHub](https://github.com/FinnancialDaemon/EventHub) (events and push) and
[InfraSetup](https://github.com/FinnancialDaemon/InfraSetup) (installer).
