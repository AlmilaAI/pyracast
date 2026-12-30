# Forecast and Comparison

## Which issue a day shows

The selection code lives in `src/pyracast/plants/`.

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
   `market_clock.py` attributes daylight deltas between D−1 09:00 and latest live forecasts
   from persisted weather, outage and export-limit metadata beside market gates.

## Must hold

- Screens and [workbooks](production-values.md) share full-precision `production_comparison`
  in `performance.py`. Stopped hours score at zero forecast. Exclude curtailed hours.
  [False zeros](full-stops.md) are missing. Production overrides [planned stops](outage-management.md).
- Members retain read and withdrawal access after eligibility changes. Support only reads.
  `filed_plan.py` preserves MWh, meter and actor. Time corrections require current revision.
  Retry missed publication reconciliation after commit. Apply historical withdrawals first.
  Keep declarations and imports separate from official scoring.
- **Comparison** uses compatible first KGÜP (official link, basis and code) on common
  pre-filing daylight hours after exclusions, including pending updates. Without joint hours,
  score forecast with meter first, otherwise KGÜP with meter. Late selections withhold KGÜP.
  Plan-only hours count in `score_intervals` but never mark a forecast hour `scored`.
  Keep displayed-energy closeness and positive-hour copy detection in `plan_comparison.py`.
- **Error / production** divides summed absolute interval errors by measured MWh on the same
  intervals. Each local calendar month and the whole selection independently count paired
  days if any, otherwise forecast days if any, otherwise plan days. Sum exact daily values
  including hidden shares. Hide ratios at or below half the summary step or the accumulated
  standing band (0.5% of dated physical MW × interval hours, excluding confirmed zero-output
  stops). Use the earliest capacity before history, only the display floor without history.
  Round shares half up to 0.1 percentage point for API and Excel.
- `day_ahead_accuracy` scores hourly misses at prior-day gates and marks recalculations missing.
- **Safe degradation:** damaged stored rows are logged, omitted from discovery and return 400
  `calculation_out_of_range` on decode. Trials never write, mail or recalculate. Copy and
  Excel exports wait during active updates unless late or unreachable.
