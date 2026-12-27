# Forecast and Comparison

## Which issue a day shows
- Forecast and saved days give basis and `latest_usable_production_day`; Forecast shows it only past
  `METER_LAG_DAYS + 3` days. From today on, a plant fed by files (`production_by_upload`) sees only
  `old_production_day`.
- Figures resting on fewer than 14 counted days of production are marked provisional on every page
  (`src/pyracast/plants/method_outlook.py`).
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location).
- Missing current or future forecasts show ordered prerequisites (layout reasons name the start date, history
  notices the counted days of the last check).
- While a plant's [delivery is off](forecast-email.md#settings), the last visible day is the later of
  the first day off and yesterday.
- Today and later keep `live_selection` over all live options, intraday too, and show update state
  (`Updating`, `Updated`, or the failure with the shown time); while updating, copy and Excel wait until
  the new figure arrives (with an explicit override once late or unreachable), and only scheduled retries send
  `Retry-After`.
- Past days (`D < plant today`) in Comparison, Forecast online, saved days and `best_selection` share one
  selection (`past_days` in `src/pyracast/plants/issue_choice.py`): only
  the [morning's](forecast-issuance.md) day-before forecasts (slot date `>= D − 1` in plant time, before first
  daylight) covering every scored interval at the day's resolution compete, ranked by smallest absolute energy error sum (1 Wh precision; newest wins
  ties; no older-forecast fallback; manual reads offer later rounds too). The automatic view of a past day on Forecast shows Comparison's hours and totals them; chosen and as-issued versions keep their own table.
- Past plan days (`Europe/Istanbul`, licensed on `D` or covered by an official KGÜP link span on `D`;
  `src/pyracast/plants/plan_source.py`) compare hourly, using only day-before forecasts whose update time and
  committed version precede 15:30 on D−1, without fallback (Comparison reports `no_forecast_before_1530`;
  Forecast online and saved days stay unavailable).
- A past day without a [holding live forecast](retrospective-values.md) shows its estimate, marked as
  calculated afterwards, else an older live forecast.
- Committed `MethodIssueVersion` rows apply once coherent (past plan days take the latest before 15:30); full and
  unknown-effect outages overlay at read time, while `as_issued=true` returns the immutable `MethodIssue` and
  frozen scenario. Past days show an as-of toggle only if figures change. Forecast keeps one series for
  unknown-effect outages and leads full-outage pairs with the stop-included figure.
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
- Intervals in full stops or unknown-effect outages (`outage=true`) and hours with a reading marked curtailed
  (`curtailed=true`, the whole hour even for one quarter) stay visible
  without differences and leave scored sums and the closest forecast's choice; so do
  [false zeros](full-stops.md), shown as missing production. Partial unknown-effect days compare normally. A [planned outage](outage-management.md) counts only in hours without production. The default range is the latest of the last 7 days with `compared_intervals > 0`, else
  yesterday.
- Where estimates come first, one range starts at the first held day. Ranges say how many daylight
  hours count; an opened day names its forecast's update and reduced service.
- Without a plan (`plan_state="none"`), the error card shows only average error and
  `forecast_error_share` (scored error sum over measured production; null at zero production).
- With an official KGÜP link (`src/pyracast/metering/official_schedules.py`) and matching basis/code, Automatic
  and pre-15:30 times pair on non-outage daylight hours (`plan_state="paired"`), setting `lower_error` on shown
  rounded values (`src/pyracast/plants/plan_comparison.py`). The KGÜP is the first version filed. Paired days set
  `plan_matches_forecast` when every compared hour equals the compared forecast or any version made before 15:30,
  rounded half-up to plan decimals (0–3) with `>= 4` positive plan hours: a compared match shows one shared card
  row, a note and no highlights; another match names the clock
  that first said these figures and keeps them. A range of matches shows one row; a mixed one
  counts them and marks a side only if its other days agree with the shown totals. Times
  `>= 15:30` score the current version (`plan_state="late"`) without KGÜP
  columns.
- Unlicensed 15-minute plants without a link compare quarters when data and `"15"` payloads exist;
  mixed ranges aggregate to 60 minutes.
- `day_ahead_accuracy` scores hourly misses at the prior day's 09:00 mail, 12:30 bid and 15:30 plan decisions.
  It pairs First KGÜP and refresh gains on matching hours, and marks recalculations as missing.

## Error cost
- For licensed plants in `Europe/Istanbul` without storage on record, `plant_month_error_cost`
  (`src/pyracast/plants/error_cost_month.py`) computes monthly imbalance and deviation (KÜPST) costs on the fly from
  `production_comparison`, stored PTF/SMF/system direction, `market_rules` rates for each Istanbul day, and outage
  revision history at D−1 09:00 (`select_incidents_from_revisions`). Nothing is stored.
- Every daylight hour falls into one group in order: **not calculated** (missing output, first plan, price/direction or
  rate; curtailed output; or `grid` outage), **outage** (full stop or outage state changed after D−1 09:00 — plan cost
  only, no forecast comparison), **no forecast** (plan cost only), or **compared** (plan vs morning forecast and
  difference). Imbalance and KÜPST sums are kept separate, rounded to whole TL on screen and kuruş in the three-sheet
  workbook (`src/pyracast/plants/error_cost_workbook.py`). Quarter-hour settlement stops both sums until implemented.
