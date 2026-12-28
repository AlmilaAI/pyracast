# Forecast and Comparison

## Which issue a day shows
- Forecast and saved days give basis and `latest_usable_production_day`; Forecast shows it only past
  `METER_LAG_DAYS + 3` days. From today on, a plant fed by files (`production_by_upload`) sees only
  `old_production_day`.
- Figures resting on fewer than 14 counted days of production are marked provisional on every page
  (`src/pyracast/plants/method_outlook.py`).
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location).
- Missing current or future forecasts show ordered prerequisites.
- While a plant's [delivery is off](forecast-email.md#settings), the last visible day is the later of
  the first day off and yesterday.
- Today and later use `live_selection`, including intraday issues. Show `Updating`, `Updated` or
  failure with the displayed time. Copy and Excel wait during updates unless late or unreachable.
  Only scheduled retries send `Retry-After`.
- For past plant days, Comparison, Forecast, saved days and `best_selection` use `past_days`
  (`src/pyracast/plants/issue_choice.py`). Only [morning](forecast-issuance.md) forecasts from
  D−1 until first daylight covering every scored interval at that day's resolution compete.
  If no candidate covers all scored intervals, retry without intervals awaiting an outage update
  in any candidate. Compare on the same remaining intervals. Other gaps still disqualify a candidate.
  Minimize summed absolute energy errors to 1 Wh. Newest wins ties.
  Manual reads offer later rounds.
- Past plan days (`Europe/Istanbul`, licensed on `D` or linked by official KGÜP on `D`,
  `src/pyracast/plants/plan_source.py`) compare hourly. The original slot and live issue must precede
  D−1 15:30. Estimates use the slot alone. Otherwise the reason is `no_forecast_before_1530`.
- A past day without a [holding live forecast](retrospective-values.md) shows its estimate, marked as
  calculated afterwards, else an older live forecast.
- Read the latest coherent committed refresh of each eligible issue, including corrections after filing.
  Apply current full stops to both origins. Unknown effects warn and preserve the usable estimate.
  Replay changed losses from stored whole power with compatible capacity. Without it, a zero export
  limit still zeros an available quarter if it covers all its daylight. Keep fully dark quarters
  unchanged. Withhold only uncertain intervals, including partial clips without enough detail.
  A download stamp covers the resulting energy, so a capacity edit can invalidate it before renewal.
- Forecast and Comparison show a failed estimate replacement only while its refusal matches the
  current inputs and no matching retry is active. Other hours stay comparable.
- Page, mail, saved days and files share one alternative at most
  (`src/pyracast/method_forecasts/other_figure.py`). Show “If the outage ends” for open outages,
  “If the outage goes on” for those ending by day's end, otherwise “Without an outage”.
  The first two retain plans. Forecast lists counted outages and loads `/forecast/return-hours/`
  on demand for the file's return-hour choices. Trials neither write, mail nor recalculate.
- Pinned revisions record in-service stations and panel capacity before full outages, with the uninterrupted
  start date when covered (with losses only if all open losses began that day); Forecast shows it only during a
  loss and omits the basis line.
- Today and later, [open loss questions](outage-management.md) follow current records; failed checks keep the
  forecast visible. Damaged stored data is logged: discovery omits the rows; decoding answers 400
  `calculation_out_of_range`.
- Forecast reads default to `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`), falling
  back from `15` to `60`.

## Comparison
- `production_comparison` (`src/pyracast/plants/performance.py`) builds one full-precision result for screens and
  workbooks (`src/pyracast/plants/comparison_workbook.py`); a row's difference is that of its shown figures. Comparison
  shows every role only interval energy errors (`MWh`/`kWh`, never daily errors or costs).
- Online and saved days show the recorded grid limits. A trial lift leaves the plan
  untouched. The selected planning column includes all 24 hours, with zero at night.
- An outage marks each overlapping interval and its day. Stopped hours score at zero forecast, partial
  stops remove only covered energy and technical limits and orders retain their MWh differences.
  A curtailed reading removes the whole hour from scoring. [False zeros](full-stops.md) appear as missing.
  [Planned stops](outage-management.md) yield to valid production. The default is the latest of the last
  seven days with `compared_intervals > 0`, else yesterday.
- Where estimates come first, one range starts at the first held day. Ranges say how many daylight
  hours count.
- Without a plan (`plan_state="none"`), the error card shows only average error and
  `forecast_error_share` (scored error sum over measured production; null at zero production).
- With an official KGÜP link (`src/pyracast/metering/official_schedules.py`) and matching basis/code, Automatic
  and pre-15:30 times pair on common daylight hours (`plan_state="paired"`), setting `lower_error` on shown
  rounded values (`src/pyracast/plants/plan_comparison.py`). The KGÜP is the first version filed. Paired days set
  `plan_matches_forecast` when every compared hour equals the compared forecast or any version made before 15:30,
  rounded half-up to plan decimals (0–3) with `>= 4` positive plan hours: a compared match shows one shared card
  row, a note and no highlights; another match names the clock
  that first said these figures before filing. Equality with a later refresh alone establishes no such clock. A mixed range
  counts them and marks a side only if its other days agree with the shown totals. Times
  `>= 15:30` score the current version (`plan_state="late"`) without KGÜP
  columns.
- Unlicensed 15-minute plants without a link compare quarters when data and `"15"` payloads exist;
  mixed ranges aggregate to 60 minutes.
- `day_ahead_accuracy` scores hourly misses at the prior day's 09:00 mail, 12:30 bid and 15:30 plan decisions.
  It pairs First KGÜP and refresh gains on matching hours, and marks recalculations as missing.
