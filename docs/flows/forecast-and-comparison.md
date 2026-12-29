# Forecast and Comparison

Selecting which forecast issue a day displays, projecting live outage scenarios, comparing
forecasts against meter readings and first KGÜP plans, and exporting portfolio workbooks.

## Where

- `src/pyracast/plants/` — `issued_forecasts.py`, `issue_choice.py` (`past_days`),
  `method_outlook.py`, `plan_source.py`, `intervals.py`; `performance.py`
  (`production_comparison`), `comparison_figure.py`, `comparison_workbook.py`,
  `plan_comparison.py`, `portfolio_workbook.py`.
- `src/pyracast/method_forecasts/other_figure.py`, `market_clock.py` — alternative outage
  scenarios and market-clock delta attribution.
- `src/pyracast/metering/official_schedules.py` — official KGÜP plan reads.

## Which issue a day shows

1. **Today and future:** use `live_selection` (paid live issues known at read time on the
   current measurement basis and location, including intraday refreshes). Default resolution
   follows `Plant.forecast_interval_minutes` (`intervals.py`), falling back from 15 to 60.
   While [delivery is off](forecast-email.md#settings), the last visible day is the later of
   first day off and yesterday. Under the minimum production-day floor in `method_outlook.py`,
   forecasts label provisional everywhere.
2. **Past days (`issue_choice.py`):** select morning candidates from D−1 until first daylight
   covering every scored interval; only when no full-coverage candidate qualifies are intervals
   awaiting any candidate's outage update dropped across all candidates and retried (other gaps
   disqualify). Pick lowest absolute error (newest wins ties). Past Turkish plan days
   (`plan_source.py`) compare hourly: live issues require **both** original slot and live issue
   before D−1 15:30, while retrospective estimates check the slot alone (else
   `no_forecast_before_1530`). Without a [holding forecast](retrospective-values.md), show
   labelled estimates, else older live issues.
3. **Overlays and scenarios:** read the latest coherent committed refresh, applying current
   full stops, replaying compatible capacity losses (withholding uncertain intervals), and
   zeroing daylight quarters under zero export limits. `other_figure.py` provides at most one
   alternative ("If the outage ends", "If the outage goes on", or "Without an outage").
   `market_clock.py` (`/forecast/market-clock/`) attributes daylight deltas between D−1 09:00
   and latest live forecasts strictly from persisted weather, outage and export-limit metadata
   beside market gates.

## Must hold

- **Single source of comparison truth:** screens and workbooks share full-precision
  `production_comparison` (`performance.py`) and [portfolio exports](production-values.md).
  Stopped hours score at zero forecast; curtailed readings remove the whole hour;
  [false zeros](full-stops.md) appear as missing; [planned stops](outage-management.md) yield
  to valid production.
- Members confirm first KGÜP through `filed-plan/` and can still read or retract it after
  eligibility changes. Support has read access only. Correcting the filing time requires the
  current revision. `filed_plan.py` preserves hourly MWh, meter identity and actor. Reconciliation
  retries missed publication after commit. Historical reads apply withdrawals first.
  Declarations and batch imports stay separate from official comparisons. See
  `tests/test_filed_plan_confirmation.py`.
- **KGÜP pairing (`plan_comparison.py`):** with an official first-KGÜP link and matching basis
  and code, pre-filing slots pair on common daylight hours (`plan_state="paired"`), setting
  `lower_error` on displayed rounded values and `plan_matches_forecast` when pre-filing
  forecasts match rounded plan hours across at least the minimum count of positive plan hours.
  Late slots score without KGÜP (`plan_state="late"`); unlinked plants show average error and
  `forecast_error_share` (`plan_state="none"`). `day_ahead_accuracy` scores hourly misses at
  prior-day decision gates and marks recalculations missing.
- **Safe degradation:** damaged stored rows are logged, omitted from discovery and return 400
  `calculation_out_of_range` on decode. Trials never write, mail or recalculate. Copy and
  Excel exports wait during active updates unless late or unreachable.
