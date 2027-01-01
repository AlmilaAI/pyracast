# Comparison scores

[Forecast and Comparison](forecast-and-comparison.md) says which issue a day shows. These
rules turn its hours into figures. Screens and [workbooks](production-values.md) share them.

## Must hold

- **Comparison** uses compatible first KGÜP (official link, basis and code) on common
  pre-filing daylight hours after exclusions, including pending updates. Without joint hours,
  score forecast with meter first, otherwise KGÜP with meter. With `intraday` our KGÜP
  forecast takes the place of the plan, live rounds only on both sides.
  Plan-only hours count in `score_intervals` but never mark a forecast hour `scored`.
  Keep displayed-energy closeness and positive-hour copy detection in `plan_comparison.py`.
- Comparison differences subtract the displayed forecast or KGÜP from displayed output. Each
  series links to its largest nonzero absolute difference in Wh, earliest instant on ties.
  Collapsed hours add complete daylight quarters but always link to the scored quarter.
- Sum exact absolute misses before rounding. Only a paired score can name a closer side.
  Subtract rounded totals for the gap in MWh, or rounded hourly averages if only those
  differ. Keep withheld scores unmarked. Production and forecast notes follow the counted
  days and scored intervals. Daily labels distinguish partly and fully provisional
  output on those intervals, or on all output of a day without a score. A day row omits a
  note only if the summary counts that day and already says it. Screen and Excel use
  `score_evidence` and `worst_interval` in `src/pyracast/plants/performance.py`.
- **Error / output** divides summed absolute interval errors by measured MWh on the same
  intervals. Each local calendar month and the whole selection independently count paired
  days if any, otherwise forecast days if any, otherwise plan days. Sum exact daily values
  including hidden shares. Hide ratios at or below half the summary step or the accumulated
  standing band (0.5% of dated physical MW × interval hours, excluding confirmed zero-output
  stops). Use the earliest capacity before history, only the display floor without history.
  Round shares half up to 0.1 percentage point for API and Excel.
- **Hours that earned nothing** say "0 TL" at their time on Forecast and in Comparison and stay
  in every sum: daylight hours with a final day-ahead price at or below zero, on days for which
  the plant's own record says market pay (`src/pyracast/metering/hour_prices.py`). GÖP also marks the final price below the [offer minimum](low-price-stops.md#day-ahead-sales). In a
  [low-price stop](low-price-stops.md) the mark replaces the word of the outage; any other outage
  keeps its word, beside the mark or alone on the band of the chart. The Comparison workbook gives the price of every hour instead.
- `day_ahead_accuracy` scores hourly misses at prior-day gates and marks recalculations missing.

## Check

Run `tests/test_comparison_scores.py`, `tests/test_plan_comparison.py`,
`tests/test_zero_price_hours.py` and `web/tests/comparison-scores.spec.ts`.
