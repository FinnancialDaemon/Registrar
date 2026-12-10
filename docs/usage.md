# Registrar and Predictor: how to use them, and how to get an advantage

Audience: you, a trader who decides and executes by hand. Status 2026-11-18: steps S0-S6 are built and reviewed (416 tests pass); S7 (the first real two-vendor LLM run) is not done, and no run on real data has happened yet. Every command below was checked against `--help` of `registrar` and `predictor` (in `.venv/bin`). If this page and the code disagree, the code wins. Design background: `plan_postgres_predictor_eval.md` and `registrar.md`.

## 1. The mental model

The system does not predict for you and does not trade. It keeps an honest, tamper-evident scoreboard, so you can find out whether any source of ideas (a rule, an LLM, Counsel's verdict, yourself) has an edge, before you risk money on it.

```
 PRODUCERS                      FILING                 SHADOW TRACKING          OUTCOMES              TRACK RECORD           GATE
 ---------                      ------                 ---------------          --------              ------------           ----
 Predictor (rule_v0,            predictor schema       (replay only: graded     label per prediction  predictor report       (nothing live
  null_random)  -- replay -->   rows, mode             by the same grader)      hit / miss /           (historic_approx,      is gated by
                                historic_approx                                 not_triggered /        research hint only)    replay)
 Analyst LLM / you  --Analysts--> registrar filing    registrar track           no_data               registrar track-record registrar gate
   (theses with a plan)  outbox   ingest (append-     simulate EVERY filed      registrar label        (live_forward, one    set / attest /
                                  only, hash-checked) version, whatever          (net of costs,         row per thesis,       check: you
                                                      Counsel/you decide        vs benchmark)          Wilson interval)      decide
```

Two modes, never mixed in one table:

| Mode | What it is | Where it lives | Counts as evidence? |
|---|---|---|---|
| `live_forward` | filed at the real time; the server stamps `ingest_time`; graded as the future arrives | schema `registrar` (permanent, append-only) | Yes, the only evidence |
| `historic_approx` | produced for an old date from bars cut by event time | schema `predictor` (rebuildable) | No: a research hint, always shown separately |

One grader (`labelling`, pure, versioned by `rule_version`) grades both, so replay and live results are comparable. Nothing in the storing or grading path is an LLM. The system decides nothing and has no route to any broker.

## 2. Setup

**Roles and database.** Seven PostgreSQL roles (two of them, `registrar_filer` and `registrar_tracker`, only matter on a `plane=hub` database: migration 0032 gives the ingest job and the tracking, gate and relay jobs their own rights and takes every right on the Hub base tables from `registrar_app`; their DSNs are `REGISTRAR_FILER_DSN` and `REGISTRAR_TRACKER_DSN`, and the Hub's reader is `registrar_ro`). The five: `registrar_owner` (migrations only), `registrar_app` (insert and select on `registrar`, append-only, but not on `filing_releases` or `filing_events`), `registrar_release` (the only role that can release a held Counsel verdict, see section 4a), `registrar_ro` (select on both schemas), `predictor_app` (full on `predictor`). Create them once as a Postgres superuser (it prompts, hidden, for each password; the script contains none):

    sudo -u postgres psql -X -d postgres -v dbname=registrar -v set_password=1 -f scripts/create_pg_role.sql

Optional variables: `skip_create_db`, `connlimit`.

**Connection strings** (one per role). Environment variables first, then `KEY=VALUE` lines in `<home>/secrets/db.env` (home is `REGISTRAR_HOME`, default `~/.registrar`; keep the file `chmod 600`, outside any repo):

| Variable | Role | Used by |
|---|---|---|
| `REGISTRAR_OWNER_DSN` | registrar_owner | `registrar migrate` only |
| `REGISTRAR_DSN` | registrar_app | filing, rules, track, label, gate, thesis, doctor |
| `REGISTRAR_RO_DSN` | registrar_ro | `registrar track-record` (refuses any other role) |
| `REGISTRAR_PREDICTOR_DSN` | predictor_app | every `predictor` command |
| `REGISTRAR_RELEASE_DSN` | registrar_release | `registrar gate release` only. Read ONLY from the environment or from `<home>/secrets/release.env` (mode 600 and owned by you, or it is refused); a copy in `db.env` is ignored and reported as an error. It never falls back to `REGISTRAR_DSN` |

A DSN looks like `postgresql://registrar_app:PASSWORD@127.0.0.1:5432/registrar`. Put the release DSN in its own file, `chmod 600 ~/.registrar/secrets/release.env`, one line `REGISTRAR_RELEASE_DSN=...`; keep it out of `db.env`, which every registrar process (and any agent running as you) reads.

**Create the schema and check it:**

    registrar migrate      # "applied: [...]" or "up to date"; run again after every update of the repo
    registrar doctor       # OK / WARN / FAIL per check; exit 1 on any FAIL

`doctor` verifies, among other things, that migrations are not pending, that `registrar_app` really cannot update or delete (privileges plus triggers), that every filed version has one simulated order, and that no evidence quote is stored.

**Price data (DataFeeder).** The predictor reads daily bars over REST from your DataFeeder (default `http://127.0.0.1:8703/v1`, override with `DATAFEEDER_URL`). It needs a bearer token in a file, default `~/.registrar/secrets/datafeeder.token`, i.e. `<REGISTRAR_HOME>/secrets/datafeeder.token` (override with `DATAFEEDER_TOKEN_FILE`). You issue the token with DataFeeder's own CLI (`datafeeder tokens create NAME --file PATH`, see `~/FinnancialDaemon/DataFeeder/README.md` and `docs/install.md`); this repo never creates or reads tokens for you. DataFeeder must also hold history for every ticker in your universe and for the benchmark (for example SPY).

**Your politics, in one config file.** Copy `examples/predictor_inputs_example.json` and change every value (the shipped numbers are labelled "example, not a recommendation": benchmark SPY, min_sample 30, a holdout window, costs, rule parameters, walk-forward windows). Copy `examples/universe_example.txt` (one `SYMBOL [valid_from [valid_to]]` per line) and replace the tickers. Nothing in the code has a default for these values.

### 2a. Role names: the `role_prefix` setting (second Registrar on one PostgreSQL service)
By default the database roles have the plain names (`registrar_owner`, `registrar_app`, `registrar_ro`, `registrar_release`, `predictor_app`). For a second Registrar (the personal database `registrar_personal`) create the roles with `scripts/create_pg_role.sql -v role_prefix=registrar_personal`, then tell the Registrar the prefix, with a closing underscore: `registrar --role-prefix registrar_personal_ migrate`, or `REGISTRAR_ROLE_PREFIX=registrar_personal_` in the environment or in `<home>/secrets/db.env` (flag first, then env, then file). The prefix is read by `migrate`, `doctor`, `report weekly` and `track-record`; the DSN variables stay `REGISTRAR_*_DSN`. Valid: empty (plain names), or lowercase letters, digits and `_`, starting with a letter, ending with `_`, at most 41 characters; it may not produce a plain role name, and it may not start with `pg_` (reserved by PostgreSQL). A flag given as an empty string (`--role-prefix ""`) forces the plain names even when the environment or `db.env` sets a prefix; an environment variable that is set but empty does the same over `db.env`.

## 3. Worked walkthrough

### 3.1 Research on history (predictor, mode `historic_approx`)

Replace paths and dates with yours. The universe is a plain file, not a trading-system group. Include names that later left the market, or the result is biased (section 5).

    cp examples/predictor_inputs_example.json ~/my_inputs.json      # edit it
    cp examples/universe_example.txt ~/my_universe.txt              # edit it

1. **Baseline first.** Replay the random predictor over the same universe and dates. It is the bar any rule has to clear:

       predictor replay --predictor null_random --config ~/my_inputs.json --universe ~/my_universe.txt --from 2022-01-03 --to 2024-12-31 --step 1 --out ~/null_replay.json

2. **Replay your rule.** `rule_v0` is a plain, explainable placeholder rule (parameters in the config under `params.rule_v0`). Its logic is yours to choose; the shipped values are an example:

       predictor replay --predictor rule_v0 --config ~/my_inputs.json --universe ~/my_universe.txt --from 2022-01-03 --to 2024-12-31 --step 1 --out ~/rule_replay.json

   Output: `mode: historic_approx`, a summary, counts and the trials line. `--step N` takes every Nth day.

3. **Walk-forward** (parameters chosen on the train window only, scored on the next window; the score of record is the concatenation of out-of-sample windows). The windows and the parameter grid come from the config (`walkforward`):

       predictor walkforward --predictor rule_v0 --config ~/my_inputs.json --universe ~/my_universe.txt --from 2020-01-03 --to 2024-12-31 --out ~/wf.json

4. **Look at the multiple-testing log.** Every run is a trial:

       predictor trials list
       predictor trials list --predictor rule_v0
       predictor trials show 3

5. **Report.** Read-only, built from the stored replay and the out-of-sample walk-forward runs (train windows never enter):

       predictor report --config ~/my_inputs.json
       predictor report --config ~/my_inputs.json --predictor rule_v0 --from 2022-01-01 --to 2024-12-31 --out ~/report.txt
       predictor report --config ~/my_inputs.json --json

6. **The sealed holdout.** The config's `holdout` window (dates are yours) is hidden from every command above. Check its state any time:

       predictor holdout status --predictor rule_v0 --config my_inputs.json

   Open it only once, at the very end, when you have finished tuning and want one final verdict. It is logged (who, when, why). `holdout status` and the `predictor report` header show how many times the window has been opened (legacy unhashed rows included). There is ONE window for all predictors, so every open after the first, whatever predictor, version or params, is another look at the same data: `holdout open` then refuses unless you add `--i-know-this-is-another-peek`. Repeating the same code+params hash is refused outright:

       predictor holdout open --predictor rule_v0 --config my_inputs.json --reason "final check after freezing parameters, 2026-12-01"

   After that, `predictor report` shows rows that touch the window for that code+params hash. Limits of what the hash covers: `code_hash` is the hash of the predictor's own module source plus its plan (`_plan`) only, NOT of shared helpers, `labelling`, `pit` or the replay code, so a change there does not change the hash; `--version` is a free string that is part of the key but proves nothing. A changed predictor is another peek at the same window, not a fresh test; the log (and the opens count) is the honest record of it.

### 3.2 How to read the report

A cohort in `predictor report` looks like this (golden example from the tests):

    == rule_v0 0.1  source=replay  replay_mode=historic_approx  params=aaaa  trials(predictor)=2
       lineages (counted once): 6   status: closed 4, not_triggered 1, no_data 1   graded n=4 (hit 3, miss 1)
       hit rate 75.00%  Wilson 95% [30.06%, 95.44%]  n=4
       expectancy 1.00% per trade   max drawdown 3.00 pct points   holding days mean 1.25 median 1.00
       excess vs benchmark SPY: mean -0.71% n=4  95% [-3.63, 2.20]
       excess vs base rate (null_random 0.1 nnnn, same dates): cohort 1.00% vs base -0.50% (n=4) = 1.50%

- **Hit rate and its interval.** The number is nothing without the Wilson 95% interval. 75% with n=4 means "anywhere from 30% to 95%". Look at the lower bound and at `n`. A hit rate is only meaningful against the base rate: with a 3% target and a 3% stop, a coin flip hits near 50%.
- **Excess vs benchmark.** Mean return of the trade versus the benchmark over the same window (no costs on the benchmark, outcomes are already net of your cost model, printed in the header). The interval must exclude zero on the positive side before you call it anything. Beating cash or SPY is the minimum.
- **Excess vs base rate.** The cohort versus `null_random` on the same event dates. This is the number that says whether the rule's selection adds anything beyond "enter on these days at random with the same plan". A rule that does not beat it has no demonstrated edge, even with a high hit rate.
- **n and suppression.** `n` is lineages counted once. Below `report.min_sample` (yours) a cohort prints counts only, no rates. Do not lower `min_sample` after seeing results.
- **`not_triggered` and `no_data`.** `not_triggered` = the entry limit was never reached (that is information about the plan's realism, not a loss). `no_data` = no bars for a name or day, counted and never dropped silently; many of them, or "no_data symbols (no bars up to the trial window end)", mean a hole in the universe or in DataFeeder.
- **Trial count.** The header prints how many predictor/parameter combinations were ever run. Try 50 variants and the best of them looks good by luck. A headline from many trials must be discounted accordingly.
- **Survivorship and other weaknesses** are printed at the end of every report ("known weaknesses"): restated bars and splits not reproduced, price-only (no news in replay), plain-list universe unless it includes names that left. The footer says it plainly: a replay is a research hint, never evidence for going live.
- **Calibration** is skipped unless predictions state a `confidence` and bins are configured; the shipped predictors state none.

### 3.3 Live (mode `live_forward`)

Live filing starts with the Analysts outbox (a separate repo, `~/FinnancialDaemon/Analysts`; `analysts filing pending` writes a bundle file) or with your own user-origin theses filed through the same bundle format. The Registrar never opens `analysts.db`.

1. **Rules (your politics for grading).** Write a JSON file with these keys, all required except the optional ones (nothing has a default): `slippage_bps`, `commission_per_order`, `notional`, `track_sessions` (list of integers), `adjustment` (a label for the corporate-action policy); optional `min_sample`, `max_ingest_lag_hours`, `provenance_required`. Example (example values, not a recommendation):

       {"slippage_bps": 5, "commission_per_order": 0, "notional": 1000, "track_sessions": [1, 5, 20, 60], "adjustment": "as_traded",
        "min_sample": 30, "provenance_required": {"analyst": [], "user": [], "earnings_filter": []}}

       registrar rules add --from ~/live_rules.json --note "initial example values"
       registrar rules show            # latest; add --all for the history

   `provenance_required` has no default: without it every frozen thesis is refused at ingest. `{"analyst": [], "user": [], "earnings_filter": []}` is the explicit way to require nothing; `rules add` wants exactly those three keys, one per origin (`earnings_filter` = a pick of the earnings filter you sent for review, graded apart from your own ideas and the Analyst's). Requiring a field the filing format cannot carry (analyst model, vendor, prompt version, predictor code hash) refuses every thesis of that origin until Analysts adds the field (section 5).

   **If your rules were added before `earnings_filter` existed** (two keys): they keep working for everything else, but a bundle holding a filter pick is refused as a whole (nothing stored, safe to retry) until you add a row with the third key. Update this code, `registrar migrate` (0026), `registrar doctor`; then `registrar rules show`, save the current values to a file, add `"earnings_filter": []` inside `provenance_required`, `registrar rules add --from FILE`; only then update Analysts. Do the rules step before the first pick is filed: while a bundle is refused, the other theses in it wait too, and a thesis filed after its entry is not counted as live. Note that a new rules row is a new rule version: the next `track` and `label` redo every filed version under it (added beside the old rows), and `track-record` shows each rule version separately (`--rule-version N` selects one).

2. **Ingest.** A bundle file or a directory of `*.json` bundles. The whole bundle is one transaction: any tamper (hash mismatch, look-ahead, conflict) refuses all of it and stores nothing. Re-ingesting is idempotent. Receipts go back to Analysts for `analysts filing confirm`:

       registrar filing ingest --from ~/bundles/bundle_001.json --receipts-out ~/receipts_001.json
       registrar filing status
       registrar thesis list --origin analyst          # or user, earnings_filter

3. **Gate, BEFORE results exist** (section 4, practice 7). Copy `examples/gate_example.json`, replace every value with your own, then:

       registrar gate set --from ~/my_gate.json --reason "criteria fixed before the first outcome"
       registrar gate show

4. **Track and label** (cron, after the close; nightly). `track` simulates every filed version (whatever Counsel or you decide) and appends a tracking row only when the result changes; `label` writes final outcomes (`hit`, `miss`, `not_triggered`, or `no_data` for a delisted name):

       registrar track
       registrar label
       registrar track --rerun          # re-simulate settled versions on revised bars (adds rows, overwrites nothing)

   Both accept `--rule-version N` and `--instance ID`. **Price source:** `registrar track` reads daily bars from DataFeeder over REST (`prices.DataFeederSource`, stdlib only; env `DATAFEEDER_URL`, `DATAFEEDER_TOKEN_FILE`, same defaults as the predictor) and refuses clearly if the token file is missing. It is tested only against a local fake feeder, **not yet run against the real DataFeeder**. See section 5.

5. **Track record** (read-only, `registrar_ro`, JSON on stdout, every cohort labelled "labelled input, not an instruction"):

       registrar track-record
       registrar track-record --origin analyst --replay-mode live_forward --min-sample 30
       registrar track-record --replay-mode historic_approx --predictor rule_v0
       registrar track-record --by-analyst-version      # split live cohorts by the Analyst model/prompt version that wrote the counted version (old filings: unknown; refused with --replay-mode historic_approx)
       # Deploy order for the Analyst version stamp (R-99): update this code, `registrar migrate` (0025), `registrar doctor`, and only then update Analysts; an older Registrar refuses bundles that carry `analyst_identity`.

   `live_forward` cohorts are grouped by rule version and origin and count one representative version per lineage; `historic_approx` cohorts are grouped by predictor and never merged with live. `--min-sample` can only be stricter than the one in your rules.

6. **Gate check.** Prints one status per criterion (`PASS`, `FAIL`, `INSUFFICIENT DATA`, `ATTESTED`, `NOT ATTESTED`). It computes no overall verdict and decides nothing. It refuses (exit 1) if no gate exists or if the gate was recorded after the first outcome it evaluates. Attestation criteria are things only you can vouch for:

       registrar gate attest role_separation --note "Unix user split done and tested 2026-12-10"
       registrar gate attest role_separation --note "withdrawn: found a hole" --revoke
       registrar gate check
       registrar gate check --rule-version 1 --instance analysts-main

   A changed gate is a new row with a reason (`gate set` again); the latest row is in force and starts with no attestations. Replace `analysts-main` with your own instance id (see `registrar filing status`).

### 3.4 Nightly hand-off and grading (`scripts/nightly.sh`, added 2026-11-21)

One script runs, in order: `analysts --home H filing pending` (saved to `BUNDLES_DIR/bundle_<UTC>.json`; when the envelope count is 0, ingest and confirm are skipped), `registrar filing ingest --from BUNDLE --receipts-out BUNDLES_DIR/receipts_<UTC>.json`, `analysts --home H filing confirm --receipts-file RECEIPTS`, `registrar track`, `registrar label`. The first failing step stops the run with its exit code (a refused bundle is never confirmed). Running ingest from cron is your choice (registrar.md section 12 left it open); the script only automates the commands you would type.

Configuration is environment only and nothing has a default: `ANALYSTS_BIN`, `REGISTRAR_BIN` (absolute paths of the two executables), `ANALYSTS_HOME`, `REGISTRAR_HOME`, `BUNDLES_DIR` (bundles and receipts are kept there, never deleted), and `REGISTRAR_DSN` (or its line in `$REGISTRAR_HOME/secrets/db.env`). A missing one refuses the run with its name. `--dry-run` prints the five steps and runs nothing. A lock directory `BUNDLES_DIR/.nightly.lock` refuses an overlapping run; a stale one (process gone) is reported and left for you to remove. Log lines carry a UTC timestamp. `registrar track` also needs the DataFeeder token (section 2).

    # crontab: example, not a recommendation; the time and every path are your choice
    # ANALYSTS_BIN=/path/to/Analysts/.venv/bin/analysts
    # REGISTRAR_BIN=/path/to/Registrar/.venv/bin/registrar
    # ANALYSTS_HOME=/path/to/.analysts
    # REGISTRAR_HOME=/path/to/.registrar
    # BUNDLES_DIR=/path/to/bundles
    # 30 23 * * 1-5  /path/to/Registrar/scripts/nightly.sh >> /path/to/nightly.log 2>&1

### 3.5 Real fills, by hand (`registrar order`, migration 0024, added 2026-11-21)

A first slice of the real-order design (registrar.md section 5): the fills you executed by hand at the broker, each linked to a thesis. `REF` is a lineage id or `INSTANCE_ID:THESIS_ID`; the version relied on defaults to the lineage's representative (approved, else the final verdict, else the latest) and its `content_hash` is stored with the fill.

    registrar order report --thesis REF [--version N] --kind entry|exit --side buy|sell --qty N --price P --at TIME [--fees F] [--broker B] [--note T]
    registrar order void ID --reason T          # at a terminal only; a void is a new row, the fill stays visible as VOIDED
    registrar order list [--thesis REF]

Refused (nothing written): an entry side that does not follow the direction (long buys, short sells; an exit takes the other side), quantity or price not above 0, negative fees, more than 6 decimals, a time without a timezone (`2026-11-12T14:35:00Z` or `-05:00`), a time in the future or before the version was frozen, an exit larger than the quantity still open in the lineage (active entries minus active exits), and an identical active report (a retry cannot double-count). Not built yet: order rows with a status history (placed, partial, cancelled...), deviation codes, exit reasons, the Operator path with `--user-said`, `missing`, `report compare`.

### 3.6 Weekly report (`registrar report weekly`, added 2026-11-21)

    registrar report weekly [--days N] [--rule-version N]      # read-only, registrar_ro, plain text; N defaults to 7

Sections: open shadow trades (state, entry, MFE/MAE), theses graded in the last N days (label, barrier, return, metric, counted or not), counts by origin, by Counsel's latest verdict and by `recommendation.action` (one representative version per lineage), and real fills beside the simulated result of the version relied on (real gross and net return on the closed quantity). The R-multiple is printed as `n/a`: labelling stores no risk per trade, so it is not computed. `thesis list --action enter|wait|avoid|none` filters on the representative version's `recommendation.action` and prints it as `action=...`.

## 4. How to get an advantage

The advantage is not a clever predictor. It is knowing, with discipline, what does not work, so you act only on things that survived honest tests. Concrete practices:

1. **Use `null_random` as the bar.** Always replay it on the same universe, dates and plan, and read "excess vs base rate". If your rule does not beat random entries with the same stop and target, it has no edge, whatever its hit rate.
2. **Never trust a result without its trial count and interval.** Read the header trial count and the Wilson interval first. Resist running one more variant; each run is logged and raises the bar. Decide the grid before you run it.
3. **Keep the holdout sealed until a final decision.** Tune on walk-forward only. Open the holdout once per predictor code hash + params hash, after freezing parameters; if it disappoints, treat the idea as failed, not as a reason to tune again (any code or params change is a new predictor and needs a new window).
4. **Live-forward is the only evidence.** A replay can only reject ideas or suggest them. Whatever passes replay still has to survive months of `live_forward` filing, where the server stamps the time and nobody can backdate.
5. **Compare the LLM against `rule_v0`.** An LLM earns trust only by beating the plain rule forward on the same universe and window ("no better than the rule" is a valid, recorded result). Do not replay an LLM over the past as evidence: it knows what followed.
6. **Count each thesis once.** Hit rates use one version per lineage; do not read per-version numbers as independent evidence (rounds of Counsel multiply one idea). Group by `origin` (analyst, user, earnings_filter) to see who adds value: your own ideas and the filter picks included. A gate scoped to `["analyst"]` counts the Analyst's ideas only.
7. **Set the gate BEFORE looking at results.** `gate set` refuses to be used retroactively (`check` fails if the gate is newer than the first outcome). Fix thresholds when you are calm and have no result in view.
8. **Judge Counsel by results.** Compare outcomes of approved versus rejected or disputed versions. A verdict that does not separate them is noise, however well argued. The verdict is checked as stored before the outcome.
9. **Treat the track record as labelled input, not instruction.** It informs you; it does not decide for you and nobody (agent or code) acts on it. The weights you give it are yours.
10. **Decide by hand from the record.** Before a real trade on an idea from a source, check: how many counted live lineages does that source have; is the lower bound of excess return after costs above zero (versus the benchmark and versus the base rate); is the drawdown tolerable for your size; is the data quality adequate. If any answer is "too few data", the answer is "small or no size", not "it looks good".

**What NOT to conclude:**
- A high hit rate says nothing without the base rate and the payoff (3% target and 3% stop is about a coin flip).
- A good replay is not a go-live. It is a hint; the report says so itself.
- A small n (below `min_sample`) is not "promising", it is unknown.
- No edge found on a free-data, price-only, 30-name universe does not prove there is none elsewhere, it proves nothing was shown here.
- `PASS` on a gate criterion is not an instruction to trade, and `INSUFFICIENT DATA` is never a pass.
- Do not conclude anything from the benchmark comparison alone if the benchmark has gaps ("n ... without benchmark bars" in the report).

### 4a. Held verdicts, the client clock, absent provenance (decided 2026-11-18, migration 0021)

- **Held verdict.** A Counsel verdict that reaches the Registrar before its thesis version is filed is `held`. It stays held: a later ingest, even of the freeze, never applies it, and nothing expires it. Only a person releases it. **What is enforced, exactly:** (a) the database: only the `registrar_release` role can insert the release row and the verdict's `applied` event (migration 0022), so `registrar_app` (filing ingest, and any bug or agent using that DSN) cannot; (b) since migration 0023 a trigger refuses any `counsel_verdicts` row whose filing is held and has no release row, whoever inserts it (it also requires a `counsel_verdict` filing of the same thesis, and the unique indexes allow one verdict per filing and one round per version); (c) the command refuses a pipe, cron or agent session without a terminal, reads the release DSN only from `<home>/secrets/release.env` (mode 600, yours) or the environment, and needs you to type the filing number at `/dev/tty` before it writes. **What is NOT enforced:** an agent or script running as the same operating-system user can read `release.env`, connect as `registrar_release` and release; the terminal check and the typed confirmation stop accidents and ordinary automation, not a determined same-user process. The barrier against such a process exists only if you harden it: keep `release.env` owned by a different OS user (for example `sudo -u registrar_rel` runs the release, file mode 600 for that user), or do not store the DSN at all and export it at a prompt only for the one command. `doctor` checks the role, its grants, the trigger and the indexes (`verdict guard`), and FAILs on a `release.env` that others can read (WARN while the role or DSN is not set up): `registrar gate release --instance ID --filing OUTBOX_ID --by "Your Name" --reason "why"`. `--by` and `--reason` are required; the server stamps when; the OS user is logged too. Rows auto-applied by the old retry before 0021 (an event, no release row) show in `gate check` as `released by applied before 0021 (auto)`, not as held. The release is an append-only row (`registrar.filing_releases`); the verdict is applied then, and the next `filing ingest` of that row returns its receipt. Releasing is refused while the version is still not filed, twice, or for anything that is not a held verdict. `gate check` lists every held verdict as `HELD, not released` or `released by NAME at TIME: reason`; a held verdict is in no count. `filing status` and `doctor` keep listing unreleased ones.
- **Verdict before outcome uses the server clock too (0023).** `verdict_timing.before_outcome` is true only if the claimed `at` is between the freeze and the decision cutoff AND the server-stamped `ingest_time` of the verdict (of its release, if later) is earlier than the cutoff. A verdict written after the cutoff is never "before", whatever `at` it claims.
- **Round** is the ordinal of a verdict within its version (max + 1). Rows written before 0023 carry the old per-lineage ordinal.
- **Future-dated rows.** A claimed `frozen_at` or verdict `at` later than the earlier of the process clock and the database clock is refused. Under a frozen (simulated) clock, as in the tests, only the simulated clock bounds it unless `clock.frozen(..., db_clock=True)`.
- **`client_received_at`** (was `received_at`) is the ingesting process's own clock, kept for audit as an unverified client claim. No cut, grade, count or ordering reads it: `live_forward` (version filed no later than the decision cutoff), `min_forward_weeks` and the late/not-live split all use the server-stamped `ingest_time`. `late_filed` and `lag_seconds` are derived from the claim and are informational only.
- **Provenance the bundle cannot carry** (analyst model, vendor, prompt version, predictor code hash) stays rule `none`: never guessed or defaulted. Every `track-record` cohort has a `provenance` block with present/absent counts per field and whether the format can carry it at all; `gate check` prints the same over the in-scope lineages; `thesis list` prints `provenance=absent` or the fields present. To restrict the live record to theses that have a field: `registrar track-record --has-provenance lens_name` (repeatable; all must be present; a field the format cannot carry selects nothing; replay cohorts are left out when it is used). `predictor report` is not changed by this.

## 5. Limits and what is not verified

- **No run on real data has happened.** Everything was tested with fixtures and a local test database. First contact with real DataFeeder bars may expose problems (missing history, split handling, speed).
- **S7 is pending:** the first real two-vendor LLM run on a throwaway VM, scored against `rule_v0`. Until it is done, nothing is known about how the LLM sources perform, and the gate criteria "LLM beats `rule_v0`" and "excess vs base rate" report `INSUFFICIENT DATA` (no forward base-rate or forward `rule_v0` series exists).
- **`registrar track` price client is built but unverified against the real feeder.** `prices.DataFeederSource` (a separate small copy of the predictor's HTTP code; registrar never imports predictor) reads bars with `asof` = the run's clock (true point-in-time) and refuses a reply lacking `point_in_time`. DataFeeder rewrites whole history on a split and has no delisting info, so splits are always empty, `delisted` is always false, and a symbol re-adjusted after the earliest filing is refused for that version (counted as an error, nothing guessed). Only the fake-feeder tests have run.
- **`historic_approx` caveats:** restated bars and some split effects are not reproduced; DataFeeder's `bars_log` is point-in-time only from its own ingest date; news history exists only from NewsFeeder's start, so replay is price-only. Slices cut by event time, not ingest time.
- **Survivorship:** a plain ticker list of names that exist today flatters any long rule. Add delisted names with `valid_from` and `valid_to` dates; where DataFeeder has no bars for them the row is `no_data` and counted.
- **Free delayed data** (about 15 minutes): fine for daily-bar research, not execution-grade. Costs are your stated slippage and commission, not measured fills.
- **Provenance gap with Analysts:** the plan wants model, vendor, prompt version, lens and predictor code hash on every thesis. Format `analysts-outbox/1` carries only the lens name and version (optional) on a thesis, plus Counsel's model and vendor on the verdict. Requiring other fields refuses every thesis until Analysts adds them. Nothing was invented.
- **Known open design items:** (a) CLOSED 2026-11-18: the holdout is opened once per (predictor, version, code hash, params hash); rows opened under the old version-keyed scheme (migration 0020) keep NULL hashes and open nothing; (b) CLOSED 2026-11-18: a held verdict now stays held until a human releases it (section 4a); (c) CLOSED 2026-11-18: `received_at` is stored as `client_received_at`, an unverified client claim (section 4a).
- **Not built:** the full real-order design (orders with status history, deviation codes, exit reasons, the Operator path; only fills exist, section 3.5), `decide`, `missing`, scorecard, by-origin and compare reports, export, REST/MCP, EventHub alerts, `predictor run` (the daily live predictor). The CLI lists exactly the commands in this page.
- Real trading (the engine in `~/agentic_trading`) stays frozen until a gate you set passes and you decide.

## 6. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `FAIL: set REGISTRAR_DSN ...` (or `_OWNER_DSN`, `_RO_DSN`, `_PREDICTOR_DSN`) | The variable is missing. Export it or put `KEY=VALUE` in `<home>/secrets/db.env`. |
| `doctor`: `FAIL migrations: pending [N]` | Run `registrar migrate` (needs `REGISTRAR_OWNER_DSN`). |
| `doctor`: `FAIL connect` | Postgres not running, wrong DSN or password, or the role script was not run. |
| `doctor`: `WARN filing archive ... missing` | Bundle archives live under `<home>/filings`; the home differs from the one used at ingest. Not an error if you restored from another machine. |
| `FAIL: PitError: cannot read the DataFeeder token file` | No token at `~/.registrar/secrets/datafeeder.token`. Issue one with the DataFeeder CLI or set `DATAFEEDER_TOKEN_FILE`. |
| `PitError: DataFeeder unreachable` or `HTTP 401` | DataFeeder is not running on port 8703 (set `DATAFEEDER_URL` if elsewhere), or the token is wrong or revoked. |
| `FAIL: no sealed holdout defined` | Add `holdout.start` and `holdout.end` to the config. |
| `HoldoutSealed` | A query touches the sealed window. Only `predictor holdout open --predictor ID --reason TEXT` lifts it, once per code+params hash (`--config` supplies the params). |
| `HoldoutAlreadyOpened` | Already opened for that predictor version; use a new version and a new window. |
| `holdout open needs --reason` (exit 2) | Pass `--reason "text"`. |
| `report.min_sample is required` | Add `report.min_sample` to the config; there is no default. |
| `FAIL: unknown predictor` | Only `rule_v0` and `null_random` exist. |
| `filing ingest`: `BundleRefused` | The whole bundle was rejected (tamper, hash, look-ahead, missing provenance rule, `analysis_request`). Nothing was stored; read the message, regenerate the bundle in Analysts. |
| `no provenance rule is stored` | Run `registrar rules add` with a `provenance_required` key (explicit empty lists are allowed). |
| `has no provenance_required.earnings_filter` | Your latest rules row predates that origin. Add a row with the three keys (section 3.3 step 1), then ingest the same bundle again. |
| `violates check constraint "lineages_origin_check"` | Migration 0026 is not applied: `registrar migrate`, then ingest the same bundle again. |
| `missing rule(s)` | `rules add` requires `slippage_bps, commission_per_order, notional, track_sessions, adjustment`. |
| `gate check` refuses | No gate row, or the gate was recorded after the first outcome. Use `gate set` before the next batch of outcomes. |
| `registrar track`: `no DataFeeder token file at ...` | Issue a token with DataFeeder's own CLI and set `DATAFEEDER_TOKEN_FILE` (section 5). |
| `track-record` refuses | `REGISTRAR_RO_DSN` missing or not the `registrar_ro` role, or no `min_sample` in the rules row and none passed. |
| Exit codes | `0` ok, `1` failed or refused, `2` usage error. |
