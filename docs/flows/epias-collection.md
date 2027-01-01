# EPİAŞ meter and plan data

## Where

`src/pyracast/epias.py` handles HTTP, allowance and sign-in.
`src/pyracast/metering/` handles admission, scheduling, storage and publication.

## How it works

1. Plants sharing an EIC retain separate connections, approval, consent and history. Activation
   requires approval and fresh evidence under both edition locks
   ([onboarding](plant-onboarding-and-approval.md), [restore](plant-trash-and-restore.md)).
2. Calls serialize. Below `max(1, min(LIVE_CALLS, limit // LIVE_SHARE))` remaining
   (`RateLimit-*`), `pause_scheduled` reserves console/live headroom. Refusals/outages pause all
   (`refusal_pause`). Sign-in backoff doubles. `market_priority.py` serves forecasts/console,
   first plans/yesterday, nightly checks, rechecks, history, then final plans.
3. Shared feeds (provider, EIC, product, ID, scope, zone, contract) outlive plants.
   [Istanbul](../IRRADIANCE.md) governs labels and nightly collection. Gaps and EIC changes split
   meter periods and code runs. Real-time/settlement renumbering splits only periods, preserving entries.
4. Outside protected mornings `market_prices.py` collects published day-ahead prices
   (never `interim-mcp`) and complete SMF/direction pairs. Monthly rechecks begin the day
   after final notification falls due (`settlement_calendar.py`, [DUY 132/A](../MARKET.md)).
   First reads count unless reviews are pending.
5. From the console start date, `seed_final_plans` checks preferred links on D+1 and D+2,
   older days once. Each unpaged `dpp-bulk` call covers ≤200 units for one day.
   Retry after 1h/6h/24h, then daily. Call failures pause all final days until one probe.

## Must hold

- Complete unit-days commit independently. Only first plans enter schedule jobs, private
  receipts, snapshots and confirmations. `ScheduleKnowledge.available_at` and sequence govern
  visibility. Multi-unit or multi-page totals require a valid common nonempty provider revision
  (currently absent). Newer `WithheldPlan` blocks earlier totals.
- `final_plan_hours` uses the latest complete `dpp_final_v1` plant call (MWh/unit).
  Only matching unit/day/contract success resolves incidents. Empty finals without first
  plans end quietly.
- Identical replies share editions. Empty means unpublished, never zero. Revision conflicts,
  missing hours and schema/plant-ID errors preserve admitted receipts and open shared incidents
  (`market_response_changed`, `official_schedule_incidents`, `final_plan_incidents`). Above-bound
  values fail only their projection. Small negatives read as zero, larger as missing
  (`plausibility.py`).
- Only `withdraw_meter_edition` withdraws hours. Withdrawn editions never count.
  New real-time IDs never inherit settlement. Changed established settlement IDs require
  [verification](platform-console.md) before settlement resumes. Platform disconnects hide
  readings but retain codes and learning until removal.
- [Claim contention](background-processing.md) applies in `metering/jobs.py`.
- Automatic links skip other plants’ linked days and “İç ihtiyaç” units no organization lists.
  Dated catalogues verify manual overrides. Contradictions mask days until revocation.
  Reverify reconnects.

## Check

`tests/test_final_plans.py` covers bulk validation, retries and isolation.
Read-only `check_market_responses` (optional `--stored-before DAY`) and
`check_settlement_corrections` yield to due work.

After live reads, settlement and recent repairs, `balancing_history.py` scans backward
(≤31 days, ≤744 hours) to 1 January 2025 or an earlier plan of a connected plant.
Hourly retries allow history to continue.

Alarm start stays fixed at the earliest of the contiguous tail, first eligible live pair at creation
or previous month at initialization. Coverage and `market_history_range` show earlier omissions.
Confirm only the first wholly unpaired window next day. Provider error bodies defer history
until then. Format changes or permanent HTTP 400/422 stop history alone.
After verifying the fix, clear only `smf:<id>:blocked`.

`report_market_coverage [--from-month YYYY-MM] [--to-month YYYY-MM] [--json]` defaults to January
2025 through this Istanbul month. Full months expected. Corrections count once per hour.
`missing_days` lists finished days below 24 matches.
