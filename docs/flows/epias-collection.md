# EPİAŞ meter and plan data

`src/pyracast/metering/` owns market collection.
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- Workspace administrators confirm the registered name of one unrestricted realtime match with at most
  one settlement result. Only local evidence affects approval and confirmation; workspace versions
  cover only visible state, receipts identify submissions and private evidence pins code, name and IDs.
- One complete platform directory per source serves all workspaces: positives last six hours
  from acquisition, absence requires acquisition since the request, earlier misses share a five-minute
  recheck, newly listed codes check settlement and incomplete answers decide nothing.
- Withdrawal ends consent; changed or lost matches replace offers; equivalent checks, delayed
  refreshes and learned settlement IDs preserve consent. Pending retries pause activation;
  manual refusal alone keeps matching offers.
- PostgreSQL permits one enabled or held connection per code. Approved confirmations connect next
  cycle (30 s; Settings refreshes every 30 s), checking both current editions under lock. Blocked
  confirmations wait outside the batch, keeping service and consent across administrator changes.
- Restore rechecks the interrupted code; only an equivalent first match preserves consent. Changed
  evidence, absence or ambiguity ends it across retries and restorations; activation needs approval.
- Platform disconnects hold codes until resolution or replacement; live rechecks stay private while
  collection continues. Omitted settlement IDs carry only for the same meter. Manual reviews use
  both directories. Ambiguous reconnects require operator selection and confirmation, including
  held codes.

## The shared market account
- One account serializes requests across workspaces. Missing/invalid credentials, 429 (at least one
  cycle; Retry-After or default) and 503 with Retry-After pause it; mid-request revocation preserves
  pauses.
- Morning-due work (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).
  Rechecks of saved plans take priority over history.

## Meter readings
- Market days and hours use Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)); nightly windows are
  region-local. Settlement arrives next month; empty means unpublished, never zero. Partial or empty
  rereads keep complete days.
- Nightly jobs retry half-hourly until 09:00 region-local, including after lost claims. Retries
  reaching cutoff move to 08:55 or later pause/lease expiry; leases ending within one cycle preclude
  that attempt. Dispatch sends one due job per cycle (~10 in the final five minutes).
  Pre-send lease loss preserves retries. At 09:00 open jobs fail; in-flight answers store.
- Collection logs sends before transmission and commits whole days/months with permit settlement;
  availability commits separately. Reconciliation recovers missing stamps and unfinished updates
  without another request. Binning, erasure and authority changes keep answers; configuration,
  revision or identity changes supersede updates.
- Identical answers share an edition; conflicting revisions and lost hours stay quarantined. Only
  confirmed `withdraw_meter_edition` notices withdraw hours.
- Collection, repair, selection and outages follow the **meter period**
  (`src/pyracast/metering/meter_periods.py`). Gaps, intervening holders or changed EIC, realtime ID
  or established settlement ID start a new period, hiding older readings and backfilling up to 90
  realtime days and 12 settlement months, skipping complete matching periods. Superseded jobs leave
  slots open for initial dispatch.
- Configurations, entries and calibration follow the **code run** (`src/pyracast/metering/code_runs.py`).
  Only gaps, EIC changes or intervening holders break it. First connection updates a compatible
  run-zero configuration in place (`src/pyracast/metering/plant_codes.py`); later runs append
  configurations. Renumbering keeps configuration, entries and calibration.
- Immutable evidence records effective and knowledge times; migration dates current heads only. New
  realtime IDs never inherit settlement. Missing/ambiguous settlement pauses new reads, keeps
  history and rechecks daily until confirmed. Changed established settlement IDs hold settlement
  until [operator verification](platform-console.md) of both IDs; realtime changes require private
  platform review while service continues.
- Schema failures create no edition; values over 10x the dated ceiling
  (`src/pyracast/metering/plausibility.py`) block plant updates. Both raise `market_response_changed`
  until success or a day after failure; transport, JSON and unpublished errors keep retry rules.
  Only a verified proposal matching the product attests a request's code. Directory lookups never
  clear a resolved settlement ID. Omitted IDs leave settlement request EIC and match date empty,
  even after reconfirmation.

## Production plans
- Plant and unit EICs identify links across renumbering and reconnection. Dated manual links win
  and check the dated catalogue on save or read; missing entries are allowed, ambiguity/failure
  blocks the operation; contradictions block saving or mask covered days until revocation,
  including shadowed automatic links.
- Console and workers share dated catalogues. Reconnecting requires fresh verification, including
  during a manual override; automatic discovery checks again when the override ends. Console
  lookups can spend a scheduled catalogue's next attempt early while respecting provider pauses,
  retry budgets and incidents; interactive refusals return form errors.
- Each complete unit-day commits independently by unit EIC and day; identical answers add a
  receipt, conflicting revisions enter quarantine, and empty responses stay unpublished.
- Plants check membership and capacity independently. First-version plan (KGÜP) totals require one
  response or a proven common revision across units and pages; unproven complete days count as
  received and allow rechecks without totals. Partial failure keeps validated siblings with the
  link eligible. Newer editions trigger another attempt; legacy snapshots stay private.
- `src/pyracast/metering/official_schedule_knowledge.py` orders per-plant decisions; dispatch
  publishes missed post-commit availability stamps.

## Checks
- Platform administrators run read-only checks, one logical call per console permit, yielding to due
  work with counts and fixed outcomes.
- `check_market_responses` compares realtime day, plan day and settlement month against current
  meter-period and plan-link records (latest eligible before `--stored-before DAY`); withheld receipts
  block older totals. `check_settlement_corrections` bounds settlement-hour changes across reads,
  rereads three months beyond nightly collection and skips months without stored hours (incomplete).
