# EPİAŞ meter and plan data

Collecting Turkish market directories, real-time generation, settlement (UEVM), official
production plans (KGÜP) and day-ahead/balancing prices from EPİAŞ.

## Where

- `src/pyracast/epias.py` — HTTP client, `RateLimit-*` allowance (`LIVE_CALLS`, `LIVE_SHARE`)
  and sign-in backoff.
- `src/pyracast/metering/` — `market_admission.py`, `market_priority.py`, `market_calendar.py`
  (pauses, priority, windows); `meter_periods.py`, `code_runs.py`, `plausibility.py`;
  `jobs.py`, `official_schedule_publication.py`, `official_schedule_knowledge.py`,
  `market_prices.py`.

## How it works

1. **Connecting:** plants sharing an EIC keep separate connections, approval, consent and
   history. Shared directory snapshots confirm matches; activation requires approval and fresh
   evidence checked under both edition locks
   ([plant-onboarding-and-approval.md](plant-onboarding-and-approval.md),
   [plant-trash-and-restore.md](plant-trash-and-restore.md)).
2. **Shared account:** one account serializes calls. `epias.py` parses `RateLimit-*` headers;
   below `max(1, min(LIVE_CALLS, limit // LIVE_SHARE))` remaining, `pause_scheduled` pauses
   scheduled history/background calls to keep console/live headroom. Refusals or outages pause
   all (`refusal_pause`); sign-in refusals back off exponentially. `market_priority.py` orders
   plans/yesterday, nightly checks, rechecks, then history, yielding to forecasts and console.
3. **Meters:** each `(provider, EIC, product, ID, scope, zone, contract)` shares one durable
   feed outliving plants. Istanbul time governs labels and nightly collection
   (`market_calendar.py`, [IRRADIANCE.md](../IRRADIANCE.md)). `meter_periods.py` breaks on
   local gaps or changed EIC/real-time/settlement IDs; `code_runs.py` breaks only on local
   gaps or EIC changes (preserving entries across renumbering).
4. **Plans and prices:** complete unit-days commit independently; `ScheduleKnowledge.available_at`
   and `official_schedule_knowledge.py` (`sequence`) govern private visibility. `market_prices.py`
   collects published day-ahead (`interim-mcp` never read) and paired SMF/direction outside
   protected morning windows. Monthly re-reads start the calendar day after the final
   notification due date (`settlement_calendar.py`, [DUY 132/A](../MARKET.md)).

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
- **Plan overrides:** dated manual links validate against dated catalogues and mask
  contradicted days until revoked; reconnects require fresh verification even with overrides.

## Check

`check_market_responses` (optional `--stored-before DAY`) and `check_settlement_corrections`
run read-only checks yielding to due work.

`report_market_coverage [--from-month YYYY-MM] [--to-month YYYY-MM] [--json]` reads stored
market rows only. It defaults to January 2025 through the current Istanbul month. Each series
uses its latest publication per hour. Complete hours require all three series. A correction
counts once per hour across series. Expected hours cover the full month. Only finished days
with fewer than 24 complete hours appear in `missing_days`.
