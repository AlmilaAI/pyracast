# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm the registered name of one unrestricted realtime match with at most
  one settlement result. Only local evidence affects approval and confirmation. Workspace versions
  cover only visible state. Receipts identify submissions. Private evidence pins code, name and IDs.
- Withdrawal ends consent. Changed or lost matches replace offers. Equivalent checks and learning a missing
  settlement ID preserve consent. Pending or failed retries pause activation. Manual refusal alone
  preserves matching offers.
- PostgreSQL permits one enabled or held connection per code. Approved confirmations connect next cycle,
  30 s after the previous ends. Settings refreshes every 30 s. Blocked confirmations wait outside the
  batch, retaining service and consent across administrator changes.
- Restore rechecks the interrupted code. Only an equivalent first match preserves consent. Changed evidence,
  absence, ambiguity or failure ends it across retries and restorations. Activation still requires approval.
- Platform disconnects hold codes until resolution or replacement. Live rechecks stay private while collection
  continues. Omitted settlement IDs carry only for the same meter.

## The shared market account
- One account serializes requests across workspaces. Missing or invalid credentials pause it.
  A 429 pauses it for at least one cycle, respecting Retry-After or the default when absent.
  A 503 with Retry-After also pauses it. Mid-request revocation preserves pauses.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hours use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)); nightly windows are
  region-local. Settlement arrives next month; empty means unpublished, never zero. Partial or empty
  rereads preserve complete days.
- Nightly jobs retry half-hourly until 09:00 region-local, including after lost claims. Retries
  reaching cutoff move to 08:55 or later pause/lease expiry; leases ending within one cycle of cutoff
  preclude that attempt. Dispatch sends one job per cycle in due order (about ten in the final five
  minutes). Pre-send lease loss preserves retries. At 09:00 open jobs fail; in-flight answers store.
- Collection logs sends before transmission and commits whole days/months with permit settlement;
  availability commits separately. Reconciliation recovers missing stamps and unfinished updates
  without another request. Binning, erasure and authority changes keep answers; configuration,
  revision or identity changes supersede updates.
- Identical answers share an edition; conflicting revisions and lost hours stay quarantined. Only
  confirmed `withdraw_meter_edition` notices withdraw hours.
- Collection, repair, selection and outages follow the **meter period**
  (`src/pyracast/metering/meter_periods.py`). Gaps, intervening holders or changed EIC, realtime ID
  or established settlement ID start a new period, hiding older readings and backfilling up to 90
  realtime days and 12 settlement months, skipping complete matching periods. Superseded jobs
  leave slots open so initial dispatch revisits them.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`).
  Only gaps, EIC changes or intervening holders break it. First connection updates a compatible
  run-zero configuration in place (`src/pyracast/metering/plant_codes.py`); later runs append
  configurations. Renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective and knowledge times; migration dates current heads only. New
  realtime IDs never inherit settlement. Missing or ambiguous settlement pauses new settlement reads,
  keeps history and rechecks daily until confirmed. A changed established ID in scheduled refresh
  holds settlement until [operator verification](platform-console.md) of both IDs; realtime continues.
- Schema failures create no edition; values over ten times the dated ceiling
  (`src/pyracast/metering/plausibility.py`) block plant updates. Both raise `market_response_changed`
  until success or a day after failure; transport, JSON and unpublished errors keep their retry rules.
  Only a verified proposal matching the product attests a request’s code. Directory lookups never
  clear a resolved settlement ID. Omitted IDs leave the settlement request’s EIC and match date
  empty, even after reconfirmation.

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
  publishes missed post-commit availability stamps.

## Checks
- Platform administrators run read-only collection checks, one logical call per console permit.
  Checks yield to due work and print counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month with current meter-period
  and plan-link records (latest eligible copy before `--stored-before DAY`). A withheld receipt blocks
  older totals. `check_settlement_corrections` bounds settlement-hour changes between reads and rereads
  three months beyond nightly collection. Months without stored hours are skipped, leaving the run
  incomplete.
