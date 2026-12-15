# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm a named, unrestricted match with one real-time and at most one settlement
  result. Only local evidence affects confirmation and approval. PostgreSQL permits one enabled or held
  connection per code.
- An approved, confirmed match can connect in the next dispatcher cycle, which starts 30 s after the
  previous one ends. The card refreshes every 30 s. Held codes wait outside the batch. The original
  decision and current service survive the wait, even across administrator changes.
- Withdrawal or changed local evidence ends consent. A restored proposal carrying an earlier person's
  acceptance can connect once its region is approved again.
- A platform disconnect holds the code until platform resolution or replacement. Console rechecks of a
  live connection keep collecting and stay hidden from the workspace.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market hours follow Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)). Settlement arrives next month.
  An empty answer means unpublished.
- Nightly jobs retry half-hourly until 09:00 region-local. The final attempt starts at 08:55 or later
  after a pause or lost lease. Losing a lease before sending keeps the scheduled retry.
  In-flight answers still store.
- Ordinary collection records sends before transmission and commits the validated whole day or month
  with permit settlement. A separate commit marks availability. Reconciliation recovers missing marks
  and unfinished plant updates without another request. Binning, erasure or changed authority cannot
  erase the answer. Projection requires the original configuration, connection revision and identity.
- Identical answers share an edition. Conflicting revisions and losses of previously reported hours
  stay quarantined. Only a confirmed notice recorded with `withdraw_meter_edition` withdraws hours.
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
- Initial collection skips complete periods under matching IDs and EIC within this meter period.
- Schema failures create no edition. Values above ten times the dated ceiling block the plant update.
  Both raise `market_response_changed` until success or a day after failure. Transport errors,
  unreadable JSON and unpublished periods keep their own retry rules.
  Only a matching verified proposal attests the code on a request. Directory retries cannot date a match.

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
  Checks yield to due work and print only counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
