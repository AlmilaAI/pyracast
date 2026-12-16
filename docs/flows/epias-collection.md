# EPİAŞ meter and plan data

[`src/pyracast/metering/`](../../src/pyracast/metering/) collects readings and first-version plans (KGÜP).
See [production-values.md](production-values.md) for selection.

## Connecting a plant
- Each plant has one connection. Plants may share a code. Approval, consent, restrictions and data stay local.
- Workspace administrators confirm a named, unrestricted match with one realtime and at most one settlement
  result. Dispatch rechecks that version for due confirmations with current approval, configuration and no
  pending verification. Cycles start 30 s after completion. The card refreshes every 30 s.
- Withdrawal or changed evidence ends consent. Restored consent requires reapproval before activation.
- A platform disconnect requires platform resolution or replacement. Hidden console rechecks keep collecting.
- At read committed isolation PostgreSQL checks revisions against the locked connection and its latest
  record. The index and trigger migration preserves history and service. Repair forward after cutover
  because valid independent connections can prevent reversal.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it. A 429
  pauses it for Retry-After or one dispatcher cycle, whichever is longer.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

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
- **Meter periods** (`src/pyracast/metering/meter_periods.py`) govern collection, repair, reading selection
  and outage detection. A revision gap, different EIC or realtime ID, or changed known settlement ID
  starts a period and hides earlier readings. Backfill covers up to 90 realtime days and 12 settlement
  months, skipping complete periods under the same IDs and EIC.
- **Code runs** (`src/pyracast/metering/code_runs.py`) break only on local revision gaps or EIC changes.
  Renumbering preserves configuration, entered values and calibration. First connection updates a blank
  or matching run-zero configuration in place (`src/pyracast/metering/plant_codes.py`). Subsequent runs
  append configurations.
- Unusable decoded answers (missing energy key, broken type/interval/page rule, or >10x power ceiling in
  `src/pyracast/metering/plausibility.py`) store nothing, fail the job and raise `market_response_changed` until
  the period succeeds or for a day after the last failure; refusals, empty and non-JSON answers keep their own
  outcomes. A resolved settlement ID is never cleared by a directory lookup.

## Production plans
- A plan link survives renumbering when plant and unit EICs match and every intervening local revision
  exists with that plant EIC, regardless of timestamps. Manual mappings win on their dates.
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
