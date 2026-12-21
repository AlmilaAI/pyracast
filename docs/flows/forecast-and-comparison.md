# Forecast and Comparison

Customers read issued forecasts in Forecast and score them against measured production in Comparison;
`src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Forecast and saved days report capacity, limit, meter point, history window and
  `latest_usable_production_day` (plain line, or warning notice with the Production import link when the
  reader can write to a file-upload plant older than `METER_LAG_DAYS + 3` days); retrospective estimates
  flag later settings. Both forecast emails show the lag warning without a link.
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location) in one read-only snapshot without provider calls.
- Missing current or future forecasts show ordered prerequisites; layout reasons name the row's start date.
  Customers see measured history counts with the local check date or that history is being gathered. Missing
  past days keep their unavailable state.
- Today and future days keep `live_selection` over all current live options (including intraday and same-day
  updates) and show update state (`Updating`, `Updated`, or failure text); only scheduled retries send
  `Retry-After`.
- Past days (`D < plant today`) in Comparison, Forecast online (`src/pyracast/plants/history.py`), saved days
  (`src/pyracast/plants/plant_days.py`) and `best_selection` share day-before interval-error selection
  (`src/pyracast/forecasts/selection.py`, `src/pyracast/plants/issue_choice.py`): only day-before forecasts
  (slot date `>= D − 1` in plant time, before first daylight) covering every scored interval at the eligible
  pool's single-day resolution compete, ranked by smallest exact `Decimal` absolute energy error sum (1 Wh
  precision; newest wins ties; intervals never mix; no fallback to older forecasts when none qualifies, while
  manual reads keep all offered options).
- Past plan days (`Europe/Istanbul`, licensed on `D` or covered by an official KGÜP link span on `D`;
  `src/pyracast/plants/plan_source.py`) select and compare hourly (60 minutes) using only day-before forecasts
  whose update time and committed version precede 15:30 `Europe/Istanbul` on D−1, with no fallback across
  15:30 (Comparison reports `no_forecast_before_1530`; Forecast online and saved days stay unavailable).
  Before the plant's first live day, pre-15:30 retrospective runs compete unmarked on Comparison and Forecast
  online; saved days stay live-only.
- Committed `MethodIssueVersion` rows apply once a day's candidates are coherent (except past plan days, which
  take the latest version committed before 15:30); full and unknown-effect outages overlay at read time on
  every horizon, while `as_issued=true` returns the immutable `MethodIssue` and frozen scenario. Past days
  show an as-of toggle only when displayed precision changes.
- Pinned capacity and outage revisions show in-service stations and panel capacity before full outages, with
  the uninterrupted start date when within coverage (with losses only if every open loss began that day).
  Unpinned, damaged or mismatched issues omit the line and log damage.
- Today and later, [open loss questions](outage-management.md) follow current records; failed checks keep the
  forecast visible. Stored-data damage is logged: discovery omits damaged rows; decoding answers 400
  `calculation_out_of_range`.
- Forecast reads default to `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`; explicit
  `15`/`60` works), fall back from `15` to `60` when absent, and render quarter days with gapless charts,
  overlaid outage bars, open hour-grouped tables and per-quarter CSVs.

## Comparison
- `production_comparison` (`src/pyracast/plants/performance.py`) builds one full-precision `ComparisonResult`
  for JSON (`PerformanceOutput`) and the two-sheet workbook (`src/pyracast/plants/comparison_workbook.py`).
  Screens and exports report only interval energy errors (`Toplam`/`Total`, `Ortalama`/`Average`) in the
  plant's energy unit (`MWh` or `kWh`, never `MW`/`kW` or ×4; no daily error, basis lines or modelled costs);
  viewer, workspace administrator and support visits see identical read-only figures. `PerformanceQuery`
  accepts only `start_date`, `end_date` and `forecast_time`.
- Intervals overlapping a full stop or unknown-effect outage stay visible (`outage=true`, `scored=false`,
  empty differences) and leave scored sums on live and retrospective ranges; partial unknown-effect days with
  scored intervals compare normally, while full-day stops report `full_outage`. Default range picks the latest
  of the last 7 days with `compared_intervals > 0` (even with missing hours), else yesterday; a multi-day
  range where every day has zero comparisons and the same reason collapses to the range line and one notice.
- With an official KGÜP link (`src/pyracast/metering/official_schedules.py`) and matching basis and plant
  code, Automatic and pre-15:30 fixed times pair on common non-outage daylight hours (`plan_state="paired"`),
  setting `lower_error` strictly on shown rounded values (`src/pyracast/plants/plan_comparison.py`). Fixed
  times `>= 15:30` score the current version (`plan_state="late"`, `"15:30 sonrası"` / `"After 15:30"` on the
  KGÜP card row) and omit KGÜP columns from list, hourly table and workbook.
- Unlicensed 15-minute plants without an official link select and compare at 15 minutes when quarter data and
  `"15"` payloads exist; mixed ranges display at 60 minutes by aggregating each day's chosen forecast.
- Phones (`< 1200 px`) show multi-day ranges as error card, coverage line and day list without an active mark;
  tapping an openable day opens the day view and `"← Günler"` / `"← Days"` restores focus. Desktop
  (`>= 1200 px`) pairs list and day side-by-side without phone navigation buttons. Workbooks have two sheets
  (`Days`/`Günler`, `Hours`/`Saatler` or `15 minutes`/`15 dakika`) with full-precision `Decimal` cells,
  display formats and no comments.
- Company production plans stay immutable via plan import endpoints; operator/lab day-ahead accuracy reads
  keep their 12:00 cutoff in `src/pyracast/method_forecasts/as_issued_reads.py`.
