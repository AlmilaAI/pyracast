# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm a named, unrestricted match with one real-time and at most one settlement
  result. Only local evidence affects confirmation and approval. PostgreSQL permits one enabled or held
  connection per code.
- Approved, confirmed matches can connect next cycle, 30 s after the
  previous cycle ends. The card refreshes every 30 s. Held codes wait outside the batch. The
  decision and current service survive the wait, even across administrator changes.
- Restore rechecks the interrupted code. Only an equivalent first match preserves consent. Withdrawal,
  changed evidence, absence, ambiguity or failure ends it across retries and restorations.
  Confirmation still requires approval.
- A platform disconnect holds the code until resolution or replacement. Console rechecks of a
  live connection keep collecting and stay hidden from the workspace.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month. An empty answer means unpublished, never
  zero. A partial or empty reread leaves the previous complete day available.
- The nightly window ends at 09:00 region-local. Jobs retry half-hourly, and a lost claim is retaken 30 minutes
  later; any retry reaching 09:00 moves forward to 08:55, or to the end of a provider pause or lost lease if
  later, for one final attempt (none if the lease ends within a cycle of 09:00). Dispatch publishes one market
  job per cycle (about ten in the final five minutes, in due order). Open jobs fail at 09:00; in-flight
  requests still store.
- A job pins connection revision, provider identity and configuration; any change supersedes it before it
  writes.
- A **meter period** (`src/pyracast/metering/meter_periods.py`) is an unbroken run of revisions measuring one
  meter identity: collection, repair, provider reading selection and outage scope follow it, while a revision
  gap, another EIC or realtime ID, a changed settlement ID or another plant holding that EIC starts a new period
  whose initial batch re-collects up to 90 days realtime and 12 settlement months and hides earlier-period
  readings.
- A **code run** (`src/pyracast/metering/code_runs.py`) breaks only on a revision gap, another EIC or another
  plant holding that EIC: configurations, entered values and calibration follow it. First connection updates the
  run-zero configuration in place when its EIC is blank or matches (`src/pyracast/metering/plant_codes.py`);
  subsequent new code runs append a configuration, while a renumbered ID starts a new meter period and keeps
  the configuration, entered values and calibration.
- An initial batch skips days and months already collected whole in the same meter period under the current IDs
  and EIC.
- Unusable decoded answers (missing energy key, broken type/interval/page rule, or >10x power ceiling in
  `src/pyracast/metering/plausibility.py`) store nothing, fail the job and raise `market_response_changed` until
  the period succeeds or for a day after the last failure; refusals, empty and non-JSON answers keep their own
  outcomes. A resolved settlement ID is never cleared by a directory lookup.

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A manual link is checked against the dated plant catalogue at save and on each read: missing evidence
  allows it, an ambiguous or failed check refuses it, and a contradiction refuses the save or marks the
  link contradicted so covered days keep failing, supply no official plan hours, and keep masking
  shadowed automatic links until revoked.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed market response (including a wrong-typed plant-list EIC) stores nothing; the job records it,
  keeps its automatic returns and stays counted in `market_response_changed` — even while a retry, backfill
  or recheck runs — until that day stores, another link takes over, or a day passes.

## Checks
- Platform administrators run read-only checks through collection, one logical call per console permit.
  Checks yield to due work, printing counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
