# Forecast and Comparison

Customers read the issued forecast per day in Forecast and score it against measured production in
Comparison; `src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Each forecast reports capacity, limit, meter point and history window from the displayed issue or
  version's inputs; Forecast and saved days carry `latest_usable_production_day`, shown only in the
  stale warning (> `METER_LAG_DAYS + 3` days, with the upload link on Forecast for writers on file-upload
  plants). Comparison and mail keep basis details; retrospective estimates flag later settings. Comparison
  workbooks name workspace and plant, show unrounded plant-unit capacity and limit, add a row when the plan
  used another issue/version, and call out differing settings.
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location) in one read-only snapshot without provider calls.
- Missing current or future forecasts show ordered prerequisites; layout reasons name the row's start date,
  and history notices show measured day progress. Missing past days keep their ordinary message.
- For past days Automatic picks the day-ahead issue closest to production (newest wins ties; outage days
  compare scored-hour sums, else newest). Committed `MethodIssueVersion` rows apply once candidates are
  coherent; full and unknown-effect outages overlay at read time on every horizon, while `as_issued=true`
  returns the immutable `MethodIssue` and frozen scenario. Today and later show update state (`Updating`,
  `Updated`, or failure text); past days show an as-of toggle only when displayed precision changes.
  Unknown-effect outages keep one series (retaining full-stop zeros, omitting incomplete totals) with an
  outage-record link; full-outage pairs lead with the stop-included figure.
- Past days retain the last coherent figures during updates. Once settled, refused or exhausted
  candidates leave the competition. If all leave, the original issues compete. On forward days,
  failures carry the displayed forecast time. Only scheduled retries include a `Retry-After` header.
- Pinned capacity and outage revisions record in-service stations and panel capacity before full outages, with
  the uninterrupted start date when within coverage (with losses only if every open loss began that day);
  Forecast shows that line only during a loss and omits the basis line. Unpinned, damaged or mismatched issues
  omit the line (logging damage). Capacity math preserves digests.
- Today and later, [open loss questions](outage-management.md) follow current records; failed checks keep the
  forecast visible.
- Past days before the first current-basis live issue show estimates ([retrospective-values.md](retrospective-values.md));
  basis switches keep recorded replays and frozen plan comparisons intact.
- Stored-data damage is logged: candidate discovery omits damaged rows; decoding answers 400
  `calculation_out_of_range`.
- Forecast reads default to `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`; explicit
  `15`/`60` works), fall back from `15` to `60` when absent, and render quarter days with gapless charts,
  overlaid outage bars, open hour-grouped tables and per-quarter CSVs.

## Comparison
- Days score their in-force figure from unrounded values, rounded once half away from zero at display
  (`src/pyracast/plants/compared_hours.py`, `src/pyracast/plants/plan_comparison.py`,
  `src/pyracast/plants/display_units.py`). Intervals overlapped by a recorded full or unknown-effect outage
  stay visible (`0` for stops) with `scored=false` and empty differences, excluded from interval MAE, plan
  verdicts and costs; full-day stops omit daily error, and unknown-effect days report `outage_impact_unknown`
  while scoring unaffected intervals. Totals, differences, MAEs, sums, verdicts and `Daily comparison` use
  `summary_decimals`; interval cells and sheets use `hourly_decimals`. Zero rounded margins tie everywhere;
  daily head-to-head verdicts populate only in automatic mode. Forecast CSVs export the shown view at
  `hourly_decimals` without trailing zeros. `PerformanceOutput` carries `display_units` so stale figures stay
  hidden.
- Comparison follows `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`): a 15-minute plant
  compares at quarters only when the issue has `"15"` and production has quarters, else at hours (summing
  quarters via `math.fsum` / 1 Wh grid, never splitting); hourly plants always use hours. Mixed ranges score at
  hours across cards, list and workbook.
- Viewers see no money values; workspace administrators and support visits see modelled costs.
- EPİAŞ First KGÜP compares plants in the market zone with confirmed meter basis and matching plant code
  against a forecast whose in-force version committed by the cutoff in `src/pyracast/plants/plan_source.py`.
  Outage days score head-to-head verdicts over scored hours only and omit standalone `plan_error_mwh`. Replay
  uses link, units, meter code, confirmed basis and latest complete edition available then; later edits leave
  earlier decisions intact. Uncertain history supplies no official total.
- Contradicted manual links mask automatic links until revoked; newer complete publications without common
  evidence block earlier totals; code mismatches show without comparison. Live and historical modes use a
  submitted plan only when the whole range lacks official hours; automatic and official leave gaps empty.
- Plan comparison stays hourly on screen (a plain-headed section above the quarter table on 15-minute days,
  never interleaved) and in Excel (separate `First KGÜP` / `Submitted plan` sheet beside `15-minute
  comparison`, preserving live/retrospective provenance). Market cutoff, submission and forecast times stay
  distinct; retrieval times and internal versions stay private.
- A recorded company plan never changes: repeats succeed, missing costs add once, all else conflicts.
