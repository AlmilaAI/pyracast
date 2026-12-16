# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm one named realtime match with at most one settlement result.
  PostgreSQL permits one enabled or held connection per code. Platform disconnects hold the code.
- Approved, confirmed matches connect on a dispatcher cycle (30 s between cycles and card refreshes).
  Held codes wait. Consent survives administrator changes, restoration and delayed refreshes.
  Withdrawal or changed relevant evidence ends consent.
- One complete platform directory per source serves every workspace. Positive matches last six hours
  from acquisition. Absence requires acquisition since the request. Earlier misses share a recheck
  after five minutes. Newly listed codes also receive a settlement check. Incomplete answers decide nothing.
- Activation checks both current editions under lock. Nightly checks can add a missing settlement ID.
  Changed identities require private platform review while existing service continues.
  Manual reviews use both directories. Ambiguous reconnects require operator selection and confirmation,
  including held codes.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
- Jobs retry half-hourly until 09:00 region-local. Lost claims return after 30 minutes.
  Retries reaching 09:00 move to 08:55 or the later end of a pause or lease. A lease ending within
  one cycle of 09:00 leaves no retry. Dispatch publishes one job per cycle in due order. At 09:00
  open jobs fail while in-flight requests still store.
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
  Checks yield to due work and print only counts and fixed outcomes.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
