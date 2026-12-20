# Forecast and Comparison

Customers read the issued forecast per day in the Forecast view and score it against measured production in
Comparison; `src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Each forecast reports capacity, effective limit, meter point and available history window from its
  recorded inputs. Panel capacity and meter point come from the hourly forecast even when differing
  from linked records; only missing fields fall back to the issue's dated capacity or configuration.
  Retrospective estimates flag settings approved later. The comparison workbook identifies workspace
  and plant; its final sheet gives capacity and limit in plant display units without energy rounding,
  adding a separate entry when the plan used another issue. The comparison screen calls out only
  differing settings for that forecast.
- A read takes only paid live issues known at read time matching the plant's current measurement
  basis: past days made before first daylight, today and later at the current location. After a
  basis switch, earlier-basis live issues no longer qualify and reads answer as when none exists.
  Reads use one read-only snapshot and call no provider.
- For a missing current or future forecast, the screen shows ordered prerequisites when available.
  Layout reasons name the affected row's start date. Customers see measured history counts with the
  local check date; preliminary coverage stays in the platform console. Until measured, customers
  see only that history is being gathered. Missing past days keep their ordinary message.
- For a past day Automatic picks the day-ahead issue closest to measured production (newest wins a tie), else
  the newest day-ahead issue, and keeps its frozen outage scenario. Today and later show the newest issue with
  full outages and outages of unknown effect recomputed from current reports; a partial outage is already in
  the figures of issues made after it was entered, from its first day. The pair names the full outage when
  only full outages are declared and keeps its general labels when an effect is unknown.
- The selected issue's pinned capacity and outage revisions show stations and panel capacity in service
  before any full outage. When records establish the uninterrupted state's start within coverage, the
  assumed-state line keeps that date for the whole plant. With losses, the date appears only if every
  open loss in that state began that day. Issues without pins omit the line. Damage or a facts digest mismatch
  logs a fault and omits the line. Capacity calculations must preserve past issues' digests.
- Today and later, [open loss questions](outage-management.md) follow current records independently.
  A failed check leaves the forecast visible.
- Past days before the first live issue day of the current measurement basis show current-basis
  estimates ([retrospective-values.md](retrospective-values.md)); switching basis does not move
  recorded replays or frozen plan comparisons.
- Stored-data damage is logged: candidate discovery omits damaged candidates, while decoding a
  selected forecast answers 400 `calculation_out_of_range`.
- Forecast reads default to `Plant.forecast_interval_minutes` (`src/pyracast/plants/intervals.py`; explicit
  `15`/`60` still works), fall back from `15` to `60` when `"15"` is absent, and render quarter days with
  gapless charts, overlaid outage bars, open-by-default hour-grouped quarter tables and per-quarter CSVs.

## Comparison
- Each day is scored with the Forecast view's pick, before outage adjustments, from energies rounded once half
  away from zero at `summary_quantum_mwh` (`src/pyracast/plants/compared_hours.py`,
  `src/pyracast/plants/display_units.py`); daily totals, differences, hourly MAEs, error sums, day verdicts
  and `Daily comparison` stay on `summary_decimals`. Hourly cells, differences and both hourly Excel sheets
  (`Hourly comparison`, `Plan`) show fixed `hourly_decimals` (`hourly_quantum_mwh`). Forecast and
  retrospective CSV energy cells are rounded at `hourly_decimals` and written without trailing zeros.
  `PerformanceOutput` carries `display_units` so the browser hides stale figures if units change live.
- Viewers see no money values; workspace administrators and support visits see modelled costs.
- The EPİAŞ First KGÜP plan is compared only for plants in the market time zone with a confirmed meter
  basis and matching plant code, against a forecast issued by the cutoff in
  `src/pyracast/plants/plan_source.py`. Replay uses the link, units, meter code, confirmed basis and
  latest complete edition available at the requested time. Later corrections, including backdated
  changes, leave earlier decisions intact. A recorded code change that created a new configuration
  preserves earlier runs. Uncertain history supplies no official total.
- A contradicted manual link masks automatic links on its dates until revoked. A newer complete
  publication without common evidence blocks earlier totals. A code mismatch allows display without
  comparison. Live and historical comparisons use a submitted plan only when the whole range lacks
  official hours. Automatic and explicit official comparisons leave those gaps empty. Excel follows
  the same selection.
- Comparison and its Excel export keep market decision cutoff, company submission and forecast times
  distinct, keeping retrieval times and internal versions private. Comparison stays hourly.
- A recorded company plan never changes: repeats succeed, missing costs add once, all else conflicts.
