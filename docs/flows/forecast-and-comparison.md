# Forecast and Comparison

Customers read the issued forecast per day in the Forecast view and score it against measured production in
Comparison; `src/pyracast/plants/` serves both. They see only the forecast method's issues, never Solcast.

## Which issue a day shows
- Each forecast reports the capacity, effective limit, meter point and available history window
  from its recorded inputs. Panel capacity and meter point come from the hourly forecast even when
  they differ from the linked records. Only a missing field falls back to the issue's dated capacity
  or configuration. A retrospective estimate flags settings approved later. The comparison
  workbook identifies the workspace and plant. Its final sheet gives capacity and limit in the
  plant's display units without rounding to the energy precision. It includes a
  separate entry when the plan used a different issue. The comparison screen calls out only
  the settings that differed for that forecast.
- A read takes only paid live issues known at read time matching the plant's current
  measurement basis: for a past day made before its first daylight, for today and later made at the plant's
  current location. After a measurement-basis switch, earlier-basis live issues no longer qualify, and without
  a matching issue the read answers as when none exists. Reads use one read-only snapshot and call no provider.
- For a missing current or future forecast, the screen shows ordered prerequisites when
  available. Layout reasons name the affected row's start date. Customers see measured history counts with the
  local check date. Preliminary coverage stays in the platform console. Until counts are measured,
  customers see only that history is being gathered. A missing past day keeps its ordinary message.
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
- Forecast reads accept 15 or 60 minutes (default 60), fall back cleanly from 15 to 60 when `"15"`
  is absent and a valid hourly payload exists, and report the served interval.

## Comparison
- Each day is scored with the Forecast view's pick, before outage adjustments, from energies rounded once half
  away from zero at the plant's `summary_quantum_mwh` (`src/pyracast/plants/compared_hours.py`,
  `src/pyracast/plants/display_units.py`), so screen, score, head-to-head summary and Excel workbook agree in
  the plant's display unit. `PerformanceOutput` carries `display_units` so the browser suppresses stale rounded
  figures if a plant's unit policy changes live.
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
- Comparison and its Excel export keep the market decision cutoff, company submission time and
  forecast times distinct. Market retrieval times and internal plan versions stay private.
- A recorded company plan never changes: a repeat is accepted, missing costs may be added once, all else
  conflicts.
- Comparison aligns at the finest common interval in power units without splitting measurements.
