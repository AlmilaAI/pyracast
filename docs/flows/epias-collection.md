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
- Market days and hours follow Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)). Settlement arrives next month.
  An empty answer means unpublished, never zero. A partial or empty reread leaves the previous
  complete day available.
- Nightly jobs retry half-hourly until 09:00 region-local, including after lost claims.
  Retries reaching 09:00 move to 08:55 or the later end of a provider pause or lease. Leases ending within
  one cycle of 09:00 preclude that final attempt. Dispatch sends one job per cycle in due order
  (about ten in the final five minutes). Losing a lease before sending preserves the retry. At 09:00 open
  jobs fail but in-flight answers still store.
- Ordinary collection logs sends before transmission and commits validated whole days or months
  with permit settlement. Availability commits separately. Reconciliation recovers missing stamps
  and unfinished plant updates without another request. Binning, erasure and authority changes
  preserve answers. Changes to configuration, connection revision or identity supersede the plant update.
- Identical answers share an edition. Conflicting revisions and lost hours stay quarantined.
  Only a confirmed notice recorded with `withdraw_meter_edition` withdraws hours.
- Collection, repair, reading selection and outages follow the **meter period** — consecutive
  revisions measuring one meter (`src/pyracast/metering/meter_periods.py`). A revision gap,
  changed EIC, realtime ID or settlement ID, or another plant holding that EIC starts a new period,
  hides older readings and triggers up to 90 realtime days and 12 settlement months of backfill.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`).
  Only revision gaps, EIC changes or another plant holding the EIC break it. First connection
  updates a run-zero configuration with blank or matching EIC in place
  (`src/pyracast/metering/plant_codes.py`). Later runs append configurations. Renumbering
  preserves configuration, entries and calibration.
- Initial collection skips complete periods under matching IDs and EIC within this meter period.
- Schema failures create no edition. Values above ten times the dated ceiling block the plant update.
  Both raise `market_response_changed` until success or a day after failure. Transport errors,
  unreadable JSON and unpublished periods keep their own retry rules.
  Only a matching verified proposal attests the code on a request. Directory retries cannot date a match.
  Directory lookups never clear a resolved settlement ID.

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
