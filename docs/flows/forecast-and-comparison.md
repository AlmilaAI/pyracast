# Forecast and Comparison

Customers read the issued forecast per day in Forecast and score it against measured production in
Comparison; `src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Each forecast reports capacity, limit, meter point and history window from its recorded inputs. Panel
  capacity and meter point come from the hourly forecast even when differing from linked records; only
  missing fields fall back to dated records. Retrospective estimates flag later-approved settings. The
  comparison workbook identifies workspace and plant; its final sheet gives capacity and limit in plant
  display units without energy rounding, adding a separate entry when the plan used another issue.
  Comparison calls out only differing settings.
- Reads take paid live issues known at read time matching the plant's current measurement basis: past days
  made before first daylight, today and later at the current location. After a basis switch, earlier-basis
  live issues no longer qualify. Reads use one read-only snapshot and call no provider.
- Missing current or future forecasts show ordered prerequisites; layout reasons name the row's start date.
  Customers see measured history counts with the local check date (preliminary coverage stays in console) or
  that history is being gathered. Missing past days keep their ordinary message.
- For past days Automatic picks the day-ahead issue closest to measured production (newest wins a tie), else
  the newest day-ahead issue, keeping its frozen outage scenario. Today and later show the newest issue with
  full and unknown-effect outages recomputed from current reports; partial outages are already in issues made
  after entry. Labels name full outages when only full outages apply.
- Pinned capacity and outage revisions show in-service stations and panel capacity before full outages, with
  the uninterrupted state's start date when within coverage (and with losses only if every open loss began
  that day). Unpinned issues, damage or digest mismatches omit the line (logging a fault on damage).
  Capacity calculations preserve past digests.
- Today and later, [open loss questions](outage-management.md) follow current records independently; a
  failed check leaves the forecast visible.
- Past days before the first live issue of the current basis show current-basis estimates
  ([retrospective-values.md](retrospective-values.md)); switching basis leaves recorded replays and frozen
  plan comparisons intact.
- Stored-data damage is logged: candidate discovery omits damaged candidates; decoding a selected forecast
  answers 400 `calculation_out_of_range`.
- Forecast reads default to `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`; explicit
  `15`/`60` still works), fall back from `15` to `60` when `"15"` is absent, and render quarter days with
  gapless charts, overlaid outage bars, open-by-default hour-grouped quarter tables and per-quarter CSVs.

## Comparison
- Each day is scored with the Forecast pick, before outage adjustments, from unrounded stored and issued
  values, rounded once half away from zero at display (`src/pyracast/plants/compared_hours.py`,
  `src/pyracast/plants/plan_comparison.py`, `src/pyracast/plants/display_units.py`). Daily totals,
  differences, interval MAEs, error sums, verdicts and `Daily comparison` use `summary_decimals`; interval
  cells and workbook interval sheets use `hourly_decimals`. A verdict names a closer side only when its
  rounded margin is non-zero; a zero rounded margin is a tie everywhere. Forecast CSV energies round at
  `hourly_decimals` without trailing zeros. `PerformanceOutput` carries `display_units` so stale figures
  stay hidden.
- Comparison follows `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`): a 15-minute
  plant compares a day at quarters only when the served issue carries `"15"` and measured production holds
  quarters, else at hours (complete quarter forecasts summed unrounded via `math.fsum`, quarter measurements
  summed on the 1 Wh grid, never splitting); an hourly plant always compares at hours. Any range where not
  every selected day qualifies for quarters is scored at hours so one interval labels the whole range, daily
  list and workbook.
- Viewers see no money values; workspace administrators and support visits see modelled costs.
- EPİAŞ First KGÜP is compared only for plants in the market time zone with a confirmed meter basis and
  matching plant code against a forecast issued by the cutoff in `src/pyracast/plants/plan_source.py`.
  Replay uses the link, units, meter code, confirmed basis and latest complete edition available at the
  requested time; later or backdated edits leave earlier decisions intact. Uncertain history supplies no
  official total.
- A contradicted manual link masks automatic links on its dates until revoked; a newer complete publication
  without common evidence blocks earlier totals; code mismatches display without comparison. Live and
  historical modes use a submitted plan only when the whole range lacks official hours; automatic and
  official modes leave gaps empty.
- Plan comparison stays hourly on screen (a plain-headed section beneath the quarter table on 15-minute
  days, never interleaved) and in Excel (separate `First KGÜP` / `Submitted plan` sheet beside `15-minute
  comparison`, preserving per-day live and retrospective provenance in automatic mode). Market cutoff,
  submission and forecast times stay distinct; retrieval times and internal versions stay private.
- A recorded company plan never changes: repeats succeed, missing costs add once, all else conflicts.
