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
  Rechecks of saved plans take priority over history.

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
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
- Links follow plant and unit EICs across renumbering. Manual links take precedence on their dates.
  Missing catalogue entries permit manual links. Ambiguity or failure blocks saving and collection.
  Contradictions prevent saving or disable existing links, masking automatic links until revocation.
- Console and workers share dated catalogues. Reconnecting requires fresh verification, including
  during a manual override. Automatic discovery checks again when the override ends.
- A console lookup or save can use a scheduled catalogue's next attempt early. Provider pauses
  still apply. The catalogue keeps its retry budget and incidents. Dependent units wait for it.
  Interactive refusals return form errors. Retry and backfill reuse valid inputs.
- Each complete solar series commits independently by unit EIC and day. Identical evidence adds
  a receipt. Conflicting answers under one revision enter quarantine.
- Plants check membership and capacity independently. Multiple units or pages require a common
  revision. Incomplete or inconsistent inputs yield no total. Newer editions trigger another attempt.
  Snapshots record inputs at projection, when they become visible. Legacy snapshots stay private.

## Checks
- Platform administrators run read-only checks through collection, one logical call per console permit.
  Checks yield to due work and print only counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
