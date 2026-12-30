# Issuing the forecast

Morning [forecasts](../FORECAST_METHOD.md#weather-to-power-chain) cover today and two days
ahead; later refreshes incorporate newer weather, readings, capacity or outage edits.

## Where

- `src/pyracast/update_clock.py` — morning, catch-up, protected and intraday windows.
- `src/pyracast/method_forecasts/` — `readiness.py`, `gate.py`, `issue.py`; `runtime.py`,
  `morning_opportunities.py`, `refresh.py`, `forecast_update_reconcile.py`,
  `forecast_update_runtime.py`.
- `src/pyracast/forecast_method/availability.py`, `src/pyracast/plants/present_version.py`,
  `src/pyracast/schema_objects.py` — inferred publication, `of_the_morning` and shadow-mail DB
  trigger.

## How it works

1. **Eligibility:** check approval, supported timezone, current facts, altitude and layout
   (`layout_refusal`) per target day (`readiness.py`). History starts from approval/creation
   bounded by production and capacity.
2. **Morning and catch-up (`update_clock.py`, `morning_opportunities.py`):** each admitted
   point collects all three days under one `MorningOpportunity` (spending once; reclaim seals
   held weather). `issue.py` tries [versions in order](../FORECAST_METHOD.md#versions) using
   runs past inferred publication (`availability.py`, fallback floor in `gate.py`) and
   publishes each day independently (tomorrow before today) after rechecking under plant lock.
   Missing days retry during catch-up; terminal outcomes pin inputs in `check_retry.outcomes`.
3. **Intraday refreshes (`refresh.py`):** after midnight only today renews (nearest open
   [gate](../MARKET.md#clock) first, no email); daytime runs renew today and (only with
   nothing lost) tomorrow until the last daylight plan deadline. Meter corrections still pass.
   When the shown day uses the base for dual tracking or an out-of-range DC-to-cap ratio,
   ignore centre arrivals and skip the bid wait. Hosted weather still counts. Updates
   retain a ratio refusal only if every served fit excludes that day's whole plant before
   outage losses. Missing centre runs alone remain retryable.
   Outage, stop-refusal or capacity commits assess today and tomorrow immediately; older days
   and recovery stay on dispatcher rounds (`forecast_update_reconcile.py`).
4. **Selection** differs for [Comparison](forecast-and-comparison.md) and
   [mail](forecast-email.md). `of_the_morning` governs retention and missing-tomorrow alarms.
5. **Sales** (`kgup_reads.py`) freeze the latest compatible paid D−1 live round.
   Require publication evidence (day check or successful refresh) and revision commitment
   before [KGÜP filing](../MARKET.md#clock) and by read time. Replay outages known then.
   Trial copy checks include outage changes while each forecast stood.
   Never select by output or fill gaps. See `test_trial_adoption.py` and `test_sales_packs.py`.

## Must hold

- **Isolation** allows one customer issue per plant, slot and day. Readers use
  `MethodIssue.objects.customer_visible()`. The
  PostgreSQL trigger in `src/pyracast/schema_objects.py` refuses email deliveries linked to
  `origin='shadow'` issues.
- **Corrections** preserve immutable live issues for recovery and scoring. Outage or
  capacity edits append `MethodIssueVersion` (or
  `MethodIssueRefusal`) from recorded weather and pre-exclusion meters without calling
  providers — bounding meter inputs no later than the target day's local midnight
  (`forecast_update_runtime.py`) so later-learned readings never leak into past calculations,
  while pinning facts, capacity, weather, layout, withdrawals and outage revisions under
  `lock_incident_plant`. [Retrospective values](retrospective-values.md)
  (`origin='retrospective'`) replace atomically.
- **Refusals and withdrawals:** layout refusals trigger neither retry nor
  [alarm](delivery-health-check.md). Withdrawn [weather](hosted-weather.md) is excluded
  through publication; replays keep original cutoffs. Permanent model gaps
  (`src/pyracast/hosted_weather/completeness.py`) never trigger waits. Account refusals stop
  history work, not morning fallbacks.
- **Payloads:** issuance writes `"60"` and coherent `"15"` payloads plus outage scenarios;
  failing `"15"` logs `method_quarter_payload_failed` without blocking `"60"`. Gross
  generation ignores temporary export limits; limit edits recompose from the timeline.

## Check

`forecast_method_status` inspects slot state read-only.
`bash deploy/one-off.sh pyracast replay_forecast_method` replays recorded inputs and fails on
drift; `compare_yesterday` calculates rounds of the day itself with and without yesterday's
readings.
