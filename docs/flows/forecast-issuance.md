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
4. **Selection:** `of_the_morning` (`present_version.py`) scores days, clears missing-tomorrow
   alarms and sets `morning_reference`; screens, downloads and updated emails show the newest
   round ([forecast-and-comparison.md](forecast-and-comparison.md),
   [forecast-email.md](forecast-email.md)).

## Must hold

- **Single standing issue and shadow isolation:** at most one customer issue stands per plant,
  slot and day. Every customer reader calls `MethodIssue.objects.customer_visible()`, and the
  PostgreSQL trigger in `src/pyracast/schema_objects.py` refuses email deliveries linked to
  `origin='shadow'` issues.
- **Immutability and recorded-input corrections:** live issues (`origin='live'`) stay immutable
  for mail recovery and scoring. Outage or capacity edits append `MethodIssueVersion` (or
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
drift.
