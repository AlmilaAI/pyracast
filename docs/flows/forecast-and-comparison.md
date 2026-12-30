# Forecast and Comparison

## Which issue a day shows

See `src/pyracast/plants/`.

1. **Live** — `live_selection` in `issued_forecasts.py` uses known paid issues for the
   current basis and location, including intraday refreshes. `intervals.py` follows
   `Plant.forecast_interval_minutes`, falling back from 15 to 60. When
   [delivery stops](forecast-email.md#settings), visibility ends on the later of yesterday
   and the first day off. Below the production-day minimum in `method_outlook.py`, label
   forecasts provisional everywhere.
2. **Past** — the clock chooses the round, never its result. `standing_forecast.py` holds
   the gates and `rounds_before`: `plan` (D−1 15:30, the default everywhere), `sale`
   (D−1 12:30) and `intraday` (one hour before each hour). The last live round visible
   strictly before the gate stands, in its newest committed edit. A day without any live
   round holds its [estimate](retrospective-values.md), which `intraday` never shows.
   `issue_choice.py` (`past_days`) applies this, [sales reports](forecast-issuance.md) share
   the gate. Comparison offers `sale` and `intraday` only on filed days where they differ,
   `intraday` beside the KGÜP forecast instead of the plan.
3. **Outages** — apply full stops and replay compatible losses on the latest coherent
   committed refresh. Withhold uncertain intervals. Zero export limits zero daylight
   quarters. `src/pyracast/method_forecasts/other_figure.py` offers at most one alternative.

## Today and tomorrow

`src/pyracast/notifications/forecast_reference.py` selects one same-day, same-basis
reference. From the [plan deadline](../MARKET.md#clock), filing plants prefer an active
confirmation, then the published first KGÜP (`src/pyracast/metering/official_schedules.py`,
collected from delivery day). Otherwise try [frozen reports](forecast-email.md#must-hold)
from successful deliveries in reverse send order, including updates and today's column.
Skip damaged reports and references with no comparable daylight or nonzero hour.
Fall back to the D−1 morning version available by 09:00 Istanbul time or the first
late morning issue. Exclude intraday rounds. Show the actual ready time and replay
outages known then. Omit provisional comparisons.

`web/src/features/forecast/forecast-changes.tsx` subtracts displayed hourly values.
Count every nonzero difference and show the largest signed move. Market lots affect
highlighting only. Group quarters hourly from plant-local midnight.
Keep positive plans outside daylight. Mark omitted daylight hours missing.
Never borrow values or infer equality from partial coverage.
Copy requires 24 complete local forecast or trial hours. Zero-fill only confirmed night gaps.
Link the first patterned gap to its cell. Serialize clipboard writes across selections.
Excel or trial conflicts block copying and downloading the rejected selection and stamp
even after refresh failure. Unavailable trials alone leave base plans eligible.
Filing plants see [standard deadlines](../MARKET.md#clock) even without a forecast.
PYS alone announces a bid extension.
On delivery day, show the next visible hour’s latest cutoff.
Advance `as_of` from request start. Polls cannot reopen deadlines.

## Must hold

- Screens and [workbooks](production-values.md) share full-precision `production_comparison`
  in `performance.py`. Stopped hours score at zero forecast. Exclude curtailed hours.
  [False zeros](full-stops.md) are missing. Production overrides [planned stops](outage-management.md).
- Members retain read and withdrawal access after eligibility changes. Support only reads.
  `filed_plan.py` preserves MWh, meter and actor. Time corrections require current revision.
  Retry missed publication reconciliation after commit. Apply historical withdrawals first.
  Keep declarations and imports separate from official scoring.
- [Comparison scores](comparison-scores.md) holds the hours, shares and closeness rules.
- Log damaged rows, omit from discovery and return 400 on decode. Trials never write, mail
  or recalculate. Copy and Excel wait during updates unless late or unreachable.

## Check

Run `tests/test_forecast_reference.py`, `tests/test_filed_plan_confirmation.py`,
`web/tests/app-interact.spec.ts` and `web/tests/return-hour-trial.spec.ts`.
