# Forecast and Comparison

Customers read the issued forecast per day in Forecast and score it against measured production in
Comparison; `src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Each forecast reports capacity, limit, meter point and history window from recorded inputs (falling back to
  dated records when missing). Retrospective estimates flag later-approved settings. The comparison workbook
  names workspace and plant, shows capacity and limit in plant units unrounded, and adds rows when plans or
  counted gates used another issue or version. Comparison notes only differing settings.
- Reads take paid live issues known at read time on the current measurement basis (past days before first
  daylight; today and later at current location) in one read-only snapshot without provider calls.
- Missing current or future forecasts show ordered prerequisites; layout reasons name the row's start date.
  Customers see measured history counts with the local check date or that history is being gathered. Missing
  past days keep their ordinary message.
- For past days Automatic picks the day-ahead issue closest to production (newest wins ties; outage days
  compare scored-hour sums, else newest). Committed `MethodIssueVersion` rows apply once a day's candidates
  are coherent; full and unknown-effect outages overlay at read time on every horizon, while `as_issued=true`
  returns the immutable `MethodIssue` and frozen scenario. Today and later show update state (`Updating`,
  `Updated`, or failure text); past days show only an as-of toggle when displayed precision changes. Labels
  name full outages when only full outages apply.
- Past days keep the last coherent figures during updates. Once settled, refused or exhausted candidates
  leave; if all leave, original issues compete. Forward failures carry displayed forecast times; only
  scheduled retries send `Retry-After`.
- Pinned capacity and outage revisions show in-service stations and panel capacity before full outages, with
  the uninterrupted start date when covered (with losses only if every open loss began that day). Unpinned,
  damaged or mismatched issues omit the line and log damage; capacity math preserves digests.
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
- Days score in-force figures from unrounded values, rounded once half away from zero at display
  (`src/pyracast/plants/compared_hours.py`, `src/pyracast/plants/plan_comparison.py`,
  `src/pyracast/plants/display_units.py`). Outage-overlapped intervals stay visible (`0` for stops) with
  `scored=false` and empty differences, excluded from MAE, verdicts and costs; full-day stops omit daily
  error, while unknown-effect days report `outage_impact_unknown` and score unaffected intervals. Summaries
  and `Daily comparison` use `summary_decimals`; interval cells and sheets use `hourly_decimals`. Zero
  rounded margins tie; daily verdicts populate only in automatic mode. Forecast CSVs export the shown view at
  `hourly_decimals` without trailing zeros. `PerformanceOutput` carries `display_units` to hide stale figures.
- Comparison follows `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`): 15-minute plants
  compare quarters only when both issue and production have quarters, else hours (summing quarters via
  `math.fsum` / 1 Wh grid, never splitting). Mixed ranges score hourly across cards, list and workbook.
- Viewers see no money; workspace administrators and support visits see modelled costs.
- EPİAŞ First KGÜP compares market-zone plants with confirmed meter basis and matching code against a forecast
  available by the gate cutoff in `src/pyracast/plants/plan_source.py`. On licensed market-zone automatic
  days, `src/pyracast/plants/counted_forecasts.py` counts the newest paid live issue and committed version
  available five minutes before each day-ahead gate (12:25 for 12:30, 15:25 for 15:30, with gate-time overlays
  never revised by later versions or stops); plan head-to-head uses the 15:30 figure instead of dropping
  verdicts after later commits, while closest-pick accuracy stays unchanged. Non-licensed and unrecorded days
  keep noon. Outage days score verdicts over scored hours only and omit standalone `plan_error_mwh` and
  `forecast_error_mwh`. Replay uses link, units, meter code, confirmed basis and latest complete edition
  available then; uncertain history supplies no official total.
- Contradicted manual links mask automatic links until revoked; newer complete publications without common
  evidence block earlier totals; code mismatches show without comparison. Live and historical modes use a
  submitted plan only when the range lacks official hours; automatic and official leave gaps empty.
- Plan comparison stays hourly on screen (a separate hourly table above ordinary accuracy on 15-minute or
  licensed days, never interleaved) and in Excel (separate `First KGÜP` / `Submitted plan` sheet beside
  `Hourly comparison` or `15-minute comparison`, carrying both counted gates and forecast times on licensed
  automatic days). Market cutoff, submission and forecast times stay distinct; retrieval times, commit times
  and internal versions stay private.
- A recorded company plan never changes: repeats succeed, missing costs add once, all else conflicts.
