# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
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
- One account serializes requests across workspaces. Missing or invalid credentials pause it.
  A 429 pauses it for Retry-After or one dispatcher cycle, whichever is longer, with a default
  pause if the header is absent. A 503 with Retry-After also pauses it. Revoking a link during
  a request preserves the pause.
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
- Plant and unit EICs identify a link across renumbering and reconnection. Manual links take precedence
  on their dates. Saving or reading one checks the dated catalogue. Missing entries are allowed,
  ambiguity or failure blocks the operation, and a contradiction blocks saving or masks all covered
  days until revocation, including shadowed automatic links.
- First-version production plan (KGÜP) totals require a single response or proof of one edition across all units and pages.
  Without proof, complete days count as received and allow rechecks but supply no total. Empty
  responses remain unpublished. On partial failure the job retains validated siblings separately
  while the link remains eligible. A read containing any page older than the last complete
  receipt cannot replace it.
- Invalid responses raise `market_response_changed` across retries and rechecks until a complete day
  arrives, the link changes or a day passes.
- `src/pyracast/metering/official_schedule_knowledge.py` orders decisions per plant. The dispatcher
  publishes any availability stamps missed after commit.

## Checks
- Platform administrators run read-only checks through collection, one logical call per console permit.
  Checks yield to due work, printing counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (latest eligible copy before any `--stored-before DAY`
  cutoff). A withheld receipt blocks older totals. `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
