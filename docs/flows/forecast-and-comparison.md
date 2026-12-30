# Forecast and Comparison

## Which issue a day shows

See `src/pyracast/plants/`.

1. **Live** — `live_selection` in `issued_forecasts.py` uses known paid issues for the
   current basis and location, including intraday refreshes. `intervals.py` follows
   `Plant.forecast_interval_minutes`, falling back from 15 to 60. When
   [delivery stops](forecast-email.md#settings), visibility ends on the later of yesterday
   and the first day off. Below the production-day minimum in `method_outlook.py`, label
   forecasts provisional everywhere.
2. **Past** — `past_days` in `issue_choice.py` considers morning issues from D−1 until
   first daylight covering all scored intervals. If none qualify, exclude intervals
   awaiting any candidate's outage update across all candidates and retry. Other gaps
   disqualify. Minimize absolute error, newest wins ties. Turkish plan days compare
   hourly. Both slot and live issue must precede D−1 15:30, estimates need only the slot
   (`no_forecast_before_1530`). Without a [holding forecast](retrospective-values.md),
   prefer labelled estimates over older live issues.
3. **Outages** — apply full stops and replay compatible losses on the latest coherent
   committed refresh. Withhold uncertain intervals. Zero export limits zero daylight
   quarters. `src/pyracast/method_forecasts/other_figure.py` offers at most one alternative.

## Today and tomorrow

`src/pyracast/notifications/forecast_reference.py` selects one same-day, same-basis
reference. From the [plan deadline](../MARKET.md#clock), filing plants prefer an active
confirmation, then the published first KGÜP (`src/pyracast/metering/official_schedules.py`).
Otherwise use the latest sent [frozen report](forecast-email.md#must-hold), then the D−1
morning version ready by 09:00 or the first late one, with outages known then. Skip damaged
or incomparable references, intraday rounds and provisional days.

`web/src/features/forecast/forecast-changes.tsx` subtracts displayed hourly values. Count
every nonzero difference. Market lots affect highlighting only. Keep positive plans outside
daylight, mark omitted hours missing and never infer equality from partial coverage.
Show [standard deadlines](../MARKET.md#clock) even without a forecast. PYS alone announces
extensions. Advance `as_of` from request start. Polls cannot reopen deadlines.

## Must hold

- Screens and [workbooks](production-values.md) share full-precision `production_comparison`
  in `performance.py`. Stopped hours score at zero forecast. Exclude curtailed hours.
  [False zeros](full-stops.md) are missing. Production overrides [planned stops](outage-management.md).
- Members retain read and withdrawal access after eligibility changes. Support only reads.
  `filed_plan.py` preserves MWh, meter and actor. Time corrections require current revision.
  Retry missed publication reconciliation after commit. Apply historical withdrawals first.
  Keep declarations and imports separate from official scoring.
- **Comparison** (`plan_comparison.py`) uses compatible first KGÜP on common pre-filing
  daylight hours after exclusions. Without joint hours score forecast with meter, otherwise
  KGÜP with meter. Late selections withhold KGÜP. Plan-only hours never mark a forecast
  hour `scored`. Gate accuracy excludes recalculations.
- **Error / production** divides summed absolute errors by measured MWh on the same intervals.
  Each month and the whole selection use paired days, otherwise forecast days, otherwise plan
  days, and sum exact values. Hide ratios at or below half the summary step or the standing
  band (0.5% of dated MW × hours, without confirmed stops). Round half up to 0.1 point.
- Log damaged rows, omit from discovery and return 400 on decode. Trials never write, mail
  or recalculate. Copy and Excel wait during updates unless late or unreachable.

## Check

Run `tests/test_forecast_reference.py`, `tests/test_filed_plan_confirmation.py` and
`web/tests/app-interact.spec.ts` for selection, withdrawal, quarters and midnight rollover.
