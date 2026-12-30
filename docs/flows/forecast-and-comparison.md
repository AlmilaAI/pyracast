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

Before the [plan deadline](../MARKET.md#clock) Forecast shows the current forecast alone.
From then on `src/pyracast/notifications/forecast_reference.py` picks one whole source for
days under a licence or an unknown regime: the active confirmation, else the first
published KGÜP (`src/pyracast/metering/official_schedules.py`), else the forecast standing
at the deadline (`src/pyracast/method_forecasts/kgup_reads.py`). Gaps never admit another
source; provisional forecasts get none, a damaged one is dropped.
Today's finished hours show output bars only. Past automatic days
reuse `/performance/` hours, where a confirmation supersedes the plan.

`web/src/features/forecast/panel/day-view.ts` builds the one view that totals, chart,
table and links read. The day's phase follows `answered_at`; `as_of` is a past forecast's
cutoff. An earlier answer never replaces the shown one.
Figures add up in displayed hourly steps. Each total needs its own daylight hours; a
difference names the hours both figures have. Keep positive plans outside daylight. Only
complete equal figures collapse. Open hours highlight from
`max(0.1 MWh, 0.05 × inverter AC MW × 1 h)`. Plants that file see
[standard deadlines](../MARKET.md#clock) even without a forecast; others no KGÜP word. PYS
alone announces a bid extension.

`forecast-actions.tsx` holds the only copy and Excel buttons and their reasons.
Copy requires 24 complete local forecast or trial hours, zero-filling only confirmed night
gaps. Serialize clipboard writes across selections. Conflicts block the rejected selection
and stamp even after refresh failure. Unavailable trials alone leave base plans eligible.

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
