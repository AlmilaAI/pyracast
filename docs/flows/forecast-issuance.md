# Issuing the forecast

Morning [forecasts](../FORECAST_METHOD.md#weather-to-power-chain) cover today and two days
ahead; rounds of the day renew them.

## Where

- `src/pyracast/update_clock.py` — all windows of the day.
- `src/pyracast/method_forecasts/` — `readiness.py`, `gate.py`, `issue.py`; `runtime.py`,
  `morning_opportunities.py`, `refresh.py`, `first_rounds.py`, `forecast_update_reconcile.py`,
  `forecast_update_runtime.py`.
- `src/pyracast/forecast_method/availability.py`, `src/pyracast/plants/present_version.py`,
  `src/pyracast/schema_objects.py` — inferred publication, `of_the_morning` and shadow-mail DB
  trigger.

## How it works

1. **Eligibility:** check approval, supported timezone, current facts, altitude and layout
   (`layout_refusal`) per target day (`readiness.py`). History starts from approval/creation
   bounded by production and capacity.
2. **Morning and catch-up (`update_clock.py`, `morning_opportunities.py`):** each admitted
   point collects its days under one `MorningOpportunity` (spending once; reclaim seals
   held weather). `issue.py` tries [versions in order](../FORECAST_METHOD.md#versions) on
   published runs (`availability.py`, fallback floor in `gate.py`) and publishes each day
   alone (tomorrow first) after rechecking under plant lock.
   Missing days retry in catch-up; terminal outcomes pin inputs in `check_retry.outcomes`.
3. **Intraday refreshes (`refresh.py`):** after midnight only today renews (nearest open
   [gate](../MARKET.md#clock) first, no email); daytime runs renew today and (only with
   nothing lost) tomorrow until the last daylight plan deadline. Meter corrections still pass.
   A day on the base for dual tracking or an out-of-range DC-to-cap ratio ignores centre
   arrivals and the bid wait, not hosted weather. Updates retain a ratio refusal only if every
   served fit excludes that day's whole plant before outage losses. Missing centre runs alone stay
   retryable.
   Outage, stop-refusal or capacity commits assess today and tomorrow at once, the rest in
   rounds (`forecast_update_reconcile.py`).
4. **First forecast (`first_rounds.py`):** where no morning left one ahead or the plant came back
   since, a round at any hour makes it: today while light remains and two days after. It waits
   for readings, at most an hour for past weather, and retries a refusal once either changed.
5. **Selection** differs for [Comparison](forecast-and-comparison.md) and
   [mail](forecast-email.md). `of_the_morning` governs retention and missing-tomorrow alarms.
6. **Sales** (`kgup_reads.py`) freeze the latest compatible paid D−1 live round of any
   method. Round (`issued_at`, stamped on saving) and revision must precede
   [KGÜP filing](../MARKET.md#clock) and the read. Replay outages known then.
   Trial copy checks include outage changes while each forecast stood.
   Never select by output or fill gaps.

## Must hold

- **Isolation:** one customer issue per plant, slot and day. Readers use
  `MethodIssue.objects.customer_visible()`; a PostgreSQL trigger (`schema_objects.py`) refuses
  emails linked to `origin='shadow'` issues.
- **Corrections** keep live issues immutable for scoring. Outage or capacity edits append
  `MethodIssueVersion` (or `MethodIssueRefusal`) from recorded weather and pre-exclusion
  meters without provider calls; meter inputs end at the target day's local midnight
  (`forecast_update_runtime.py`), so later readings never leak into the past. Facts, capacity,
  weather, layout, withdrawals and outage revisions stay pinned under `lock_incident_plant`.
  [Retrospective values](retrospective-values.md) replace atomically.
- **Refusals and withdrawals:** layout refusals neither retry nor
  [alarm](delivery-health-check.md). Withdrawn [weather](hosted-weather.md) is excluded
  through publication; replays keep original cutoffs. Permanent model gaps
  (`hosted_weather/completeness.py`) never cause waits. Account refusals stop history work,
  not morning fallbacks.
- **Payloads:** `"60"` and coherent `"15"` with outage scenarios; a failing `"15"` logs
  `method_quarter_payload_failed` without blocking `"60"`. Gross generation ignores temporary
  export limits.

## Check

`forecast_method_status` shows slot state.
`bash deploy/one-off.sh pyracast replay_forecast_method` replays recorded inputs and fails on
drift; `compare_yesterday` compares rounds with and without yesterday's readings.
