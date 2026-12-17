# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm the registered name of one unrestricted realtime match with at most
  one settlement result. Only local evidence affects approval and confirmation. Workspace versions
  cover only visible state. A receipt identifies the submission. Private evidence pins code, name and IDs.
- Withdrawal ends consent. Changed or lost matches replace offers. Equivalent checks and learning a missing
  settlement ID preserve consent. Pending or failed retries pause activation. Manual refusal alone
  preserves matching offers.
- PostgreSQL permits one enabled or held connection per code. Approved confirmations can connect next cycle,
  30 s after the previous cycle ends. Settings refreshes every 30 s. Blocked confirmations wait outside the
  batch, retaining service and consent across administrator changes.
- Restore rechecks the interrupted code. Only an equivalent first match preserves consent. Changed evidence,
  absence, ambiguity or failure ends it across retries and restorations. Activation still requires approval.
- Platform disconnects hold codes until resolution or replacement. Live rechecks stay private and collection
  continues. An omitted settlement ID carries only for the same meter or explicit console review of a live
  or operator-held code.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it.
  A 429 pauses it for at least one cycle, respecting Retry-After or the default when absent.
  A 503 with Retry-After also pauses it. Mid-request revocation preserves pauses.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hours use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)). Settlement arrives next month.
  An empty answer means unpublished, never zero. Partial or empty rereads preserve complete days.
- Nightly jobs retry half-hourly until 09:00 region-local, including after lost claims.
  Retries reaching cutoff move to 08:55 or later pause or lease expiry. A lease ending within
  one cycle of cutoff precludes that attempt. Dispatch sends one job per cycle in due order
  (about ten in the final five minutes). Pre-send lease loss preserves retries. At 09:00 open
  jobs fail but in-flight answers still store.
- Collection logs sends before transmission and commits validated whole days or months
  with permit settlement. Availability commits separately. Reconciliation recovers missing stamps
  and unfinished plant updates without another request. Binning, erasure and authority changes
  preserve answers. Configuration, revision or identity changes supersede plant updates.
- Identical answers share an edition. Conflicting revisions and lost hours stay quarantined.
  Only confirmed notices through `withdraw_meter_edition` withdraw hours.
- Collection, repair, reading selection and outages follow the **meter period** — consecutive
  revisions measuring one meter (`src/pyracast/metering/meter_periods.py`). A revision gap,
  changed EIC, realtime ID or settlement ID, or another plant holding that EIC starts a new period,
  hides older readings and triggers up to 90 realtime days and 12 settlement months of backfill.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`).
  Only revision gaps, EIC changes or another holder break it. First connection
  updates a run-zero configuration with blank or matching EIC in place
  (`src/pyracast/metering/plant_codes.py`). Later runs append configurations. Renumbering
  preserves configuration, entries and calibration.
- Initial collection skips complete periods under matching IDs and EIC within this meter period.
- Schema failures create no edition. Values above ten times the dated ceiling block the plant update.
  Both raise `market_response_changed` until success or a day after failure. Transport errors,
  unreadable JSON and unpublished periods keep their own retry rules.
  Only a verified proposal matching the product attests a request’s code.
  Directory lookups never clear a resolved settlement ID. Retaining an omitted ID on
  restore or retry leaves the settlement request’s EIC and match date empty.

## Production plans
- Plant and unit EICs identify a link across renumbering and reconnection. Dated manual links
  take precedence. Saving or reading one checks the dated catalogue. Missing entries are allowed,
  ambiguity or failure blocks the operation, and a contradiction blocks saving or masks all covered
  days until revocation, including shadowed automatic links.
- First-version plan (KGÜP) totals require one response or proven edition across units and pages.
  Unproven complete days count as received and allow rechecks without totals. Empty responses remain
  unpublished. On partial failure the job retains validated siblings separately
  while the link remains eligible. Any older page prevents replacing the last complete receipt.
- Invalid responses raise `market_response_changed` across retries and rechecks until a complete day
  arrives, the link changes or a day passes.
- `src/pyracast/metering/official_schedule_knowledge.py` orders decisions per plant. The dispatcher
  publishes any availability stamps missed after commit.

## Checks
- Platform administrators run read-only collection checks, one logical call per console permit.
  Checks yield to due work and print counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month with current meter-period
  and plan-link records (latest eligible copy before any `--stored-before DAY`
  cutoff). A withheld receipt blocks older totals. `check_settlement_corrections` bounds
  settlement-hour changes between reads and rereads three months beyond nightly collection.
  Months without stored hours are skipped, leaving the run incomplete.
