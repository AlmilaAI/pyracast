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

`src/pyracast/notifications/forecast_reference.py` applies the regime on delivery day D
(excluding unlicensed days, even transmission or aggregator rows, while preserving
unknown-regime and timezone rules). Before the [plan deadline](../MARKET.md#clock)
(D−1 15:30 Istanbul), Forecast shows the current forecast alone with deadlines. From
15:30, eligible days select one whole source before comparing — active confirmation
(withdrawals applied first, matching basis), else compatible published first KGÜP
(`src/pyracast/metering/official_schedules.py`, one snapshot, matching meter and basis),
else `kgup_forecast` (`src/pyracast/method_forecasts/kgup_reads.py`). Gaps or zero
overlap never admit another source; provisional comparisons are omitted. Today's finished
hours with complete readings (`outlook_readings.py`) appear as output bars without mixing
the forecast total; readings failures leave the forecast usable. Past automatic days reuse
`/performance/` hours and allow a compatible active confirmation to supersede the plan
there only.

`web/src/features/forecast/` drives totals, chart, table, jump link and deadlines from
one hourly model using `display_units` `scale` and `hourly_decimals`. Differences
subtract later minus earlier in integer display steps after hourly aggregation from
plant-local midnight. Equal live columns and step line collapse only for complete
comparable hours all equal. Open hours highlight after 15:30 at
`max(0.1 MWh, 0.05 × inverter AC MW × 1 h)` when AC is known. Eligible plants see
[standard deadlines](../MARKET.md#clock) (12:30, 15:30, 18:00, and on D both H−30 KGÜP
and H−60 intraday cutoffs) with monotonic `as_of` clock resync and bounded post-gate
refresh.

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

Run `tests/test_forecast_reference.py`, `tests/test_filed_plan_confirmation.py` and
`web/tests/app-interact.spec.ts` for selection, withdrawal, quarters and midnight rollover.
