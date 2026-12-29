# Forecast and Comparison

## Which issue a day shows
- Forecast and saved days give basis and `latest_usable_production_day`, visible past
  `METER_LAG_DAYS + 3` days. Upload-only plants see `old_production_day` from today.
- Under 14 production days means provisional everywhere (`src/pyracast/plants/method_outlook.py`).
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location).
- Missing current or future forecasts show ordered prerequisites.
- While a plant's [delivery is off](forecast-email.md#settings), the last visible day is the later of
  the first day off and yesterday.
- Today and later use `live_selection`, including intraday issues. Show `Updating`, `Updated` or
  failure with the displayed time. Copy and Excel wait during updates unless late or unreachable.
  Only scheduled retries send `Retry-After`.
- Historical comparison views use `past_days` (`src/pyracast/plants/issue_choice.py`).
  [Morning](forecast-issuance.md) candidates from D−1 until first daylight must cover every
  scored interval at the day's resolution. If none qualify, remove intervals awaiting any
  candidate's outage update from every score and retry. Other gaps disqualify.
  Minimize total absolute error to 1 Wh, newest winning ties. Manual reads include later rounds.
- Past plan days (`Europe/Istanbul`, licensed on `D` or linked by official KGÜP on `D`,
  `src/pyracast/plants/plan_source.py`) compare hourly. The original slot and live issue must precede
  D−1 15:30. Estimates use the slot alone. Otherwise the reason is `no_forecast_before_1530`.
- Without a [holding forecast](retrospective-values.md), label estimates calculated afterwards.
  Fall back to older live issues.
- Read the latest coherent committed refresh of each eligible issue, including corrections after filing.
  Apply current full stops to both origins. Unknown effects warn and preserve the usable estimate.
  Replay losses from stored whole power with compatible capacity. Otherwise withhold uncertain
  intervals. New equipment losses preserve previously unrestricted zero hours. A zero export
  limit covering a quarter’s daylight zeros it. Dark quarters keep their energy under grid limits.
  Download stamps track the resulting energy even before renewal.
- Forecast and Comparison share the selected live call’s update status. Estimate failures apply
  only to matching inputs until a fresh attempt. Unaffected hours stay comparable.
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
- Market-clock deltas (`/forecast/market-clock/`, `src/pyracast/method_forecasts/market_clock.py`)
  compare daylight hours from the D−1 09:00 `Europe/Istanbul` morning issue with the latest live
  forecast (newest chronological live issue on past days), attributing deltas strictly from
  persisted weather, outage and export-limit metadata beside `12:30`/`15:30`/`H−30` gates.

## Comparison
- Screens and workbooks (`src/pyracast/plants/comparison_workbook.py`) share full-precision
  `production_comparison` (`src/pyracast/plants/performance.py`). Every role sees interval
  errors in MWh/kWh from displayed figures.
- Online and saved days show grid limits. Trials preserve all 24 plan hours, including night zeros.
- An outage marks each overlapping interval and its day. Stopped hours score at zero forecast, partial
  stops remove only covered energy and technical limits and orders retain their MWh differences.
  A curtailed reading removes the whole hour from scoring. [False zeros](full-stops.md) appear as missing.
  [Planned stops](outage-management.md) yield to valid production. The default is the latest of the last
  seven days with `compared_intervals > 0`, else yesterday.
- Ranges start with the first held day and count daylight hours.
- Without a plan (`plan_state="none"`), the error card shows only average error and
  `forecast_error_share` (scored error sum over measured production; null at zero production).
- With an official KGÜP link (`src/pyracast/metering/official_schedules.py`) and matching basis/code, Automatic
  and pre-15:30 times pair on common daylight hours (`plan_state="paired"`), setting `lower_error` on shown
  rounded values (`src/pyracast/plants/plan_comparison.py`). The KGÜP is the first version filed. Paired days set
  `plan_matches_forecast` when every compared hour equals the compared forecast or any version made before 15:30,
  rounded half-up to plan decimals (0–3) with `>= 4` positive plan hours.
  Compared matches share one unhighlighted row and note. Other matches name the earliest pre-filing
  clock. Later equality proves no clock. Mixed ranges count matches and highlight only when remaining
  days agree with totals. Times `>= 15:30` score without KGÜP (`plan_state="late"`).
- Unlicensed 15-minute plants without a link compare quarters when data and `"15"` payloads exist;
  mixed ranges aggregate to 60 minutes.
- `day_ahead_accuracy` scores hourly misses at the prior day's 09:00 mail, 12:30 bid and 15:30 plan decisions.
  It pairs First KGÜP and refresh gains on matching hours, and marks recalculations as missing.
