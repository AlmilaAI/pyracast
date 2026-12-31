# EPİAŞ meter and plan data

## Where

- `src/pyracast/epias.py` handles HTTP, allowance and sign-in backoff.
- `src/pyracast/metering/` contains admission, scheduling, storage and publication.

## How it works

1. **Connections.** Plants sharing an EIC retain separate connections, approval, consent and
   history. Activation requires approval and fresh evidence under both edition locks
   ([onboarding](plant-onboarding-and-approval.md), [restore](plant-trash-and-restore.md)).
2. **Shared account.** Calls serialize. Below `max(1, min(LIVE_CALLS, limit // LIVE_SHARE))`
   remaining (`RateLimit-*`), `pause_scheduled` reserves console/live headroom. Refusals and
   outages pause all (`refusal_pause`). Sign-in backoff doubles. `market_priority.py` orders
   plans/yesterday, nightly checks, rechecks, then history, yielding to forecasts and console.
3. **Meters.** Each (provider, EIC, product, ID, scope, zone, contract) shares a feed outliving
   plants. Istanbul governs labels and nightly collection ([IRRADIANCE.md](../IRRADIANCE.md)).
   `meter_periods.py` splits at gaps or changed EIC/real-time/settlement IDs. `code_runs.py`
   splits only at gaps or EIC changes, preserving entries across renumbering.
4. **Plans and prices.** Complete unit-days commit independently. `ScheduleKnowledge.available_at`
   and `official_schedule_knowledge.py` (sequence) govern private visibility. Outside protected
   mornings `market_prices.py` collects published day-ahead prices (never `interim-mcp`) and
   whole SMF/direction pairs. Monthly rechecks start the day after final notification falls
   due (`settlement_calendar.py`, [DUY 132/A](../MARKET.md)). First reads count unless reviews are pending.

## Must hold

- **Multi-unit KGÜP integrity:** EPİAŞ names no revision, so multi-unit or multi-page results
  publish no KGÜP total without a common, valid, non-empty provider revision
  (`official_schedule_publication.py`). A newer `WithheldPlan` decision blocks using an earlier
  valid total (`official_schedule_knowledge.py`).
- **Quarantine over corruption:** identical replies share an edition; empty replies mean
  unpublished, never zero. Conflicting revisions, lost hours, or schema failures (including
  mismatched plant IDs) quarantine without overwriting the last admitted receipt and open
  shared incidents (`market_response_changed`, `official_schedule_incidents`). Values above
  `plausibility.py` bounds fail only that projection; small negatives read as zero, larger as
  missing.
- **Identity and withdrawal safety:** only `withdraw_meter_edition` withdraws stored hours;
  withdrawn editions never count. New real-time IDs never inherit settlement; changed
  established settlement IDs hold settlement pending [operator verification](platform-console.md).
  Platform disconnects hold codes privately (screens hide held readings; forecasts keep
  learning until code removal).
- **Contended locks:** claim-stage lock contention in `metering/jobs.py` uses
  [background-processing.md](background-processing.md).
- **Own-need units:** automatic links omit an "İç ihtiyaç" unit no organization lists.
- **Plan overrides:** dated manual links validate against dated catalogues and mask
  contradicted days until revoked; reconnects require fresh verification even with overrides.

## Check

`check_market_responses` (optional `--stored-before DAY`) and `check_settlement_corrections`
run read-only, yielding to due work.

After live reads, settlement and recent repairs, `balancing_history.py` scans backward
(≤31 days, ≤744 hours) to 1 January 2025 or an earlier plan on a connected plant’s
unrevoked mapping. Unsuccessful reviews and incomplete repairs retry hourly without blocking history.

Alarms start at the earliest of the contiguous tail, first eligible live pair at creation
or previous month at initialization. It stays fixed. Coverage and `market_history_range`
show earlier omissions. Confirm only the first wholly unpaired window next day.
Provider error bodies defer history until then. Changed formats or permanent HTTP 400/422
stop history alone. After verifying a fix, clear only
`smf:<id>:blocked` to resume.

`report_market_coverage [--from-month YYYY-MM] [--to-month YYYY-MM] [--json]` defaults to January
2025 through this Istanbul month. It counts corrections once per hour, expects full months
and lists finished days below 24 matches (`missing_days`).
