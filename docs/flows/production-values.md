# Production values

Entering, importing, validating, selecting and exporting plant meter readings.

## Where

- `src/pyracast/plants/` — `production_import_review.py`, `production_import_analysis.py`,
  `production_import_clock.py` (`daylight_sample`), `production_import_runtime.py`,
  `reading_checks.py`, `sensor_readings.py`; `plant_export.py`, `portfolio_csv.py`,
  `portfolio_workbook.py`.
- `src/pyracast/orchestration/portfolio.py`, `src/pyracast/api/portfolio.py` — portfolio
  exports.
- `web/src/features/production/sunrise-test-model.ts`, `web/src/lib/exports.ts` — sunrise
  preview and browser exports.

## How it works

1. **Selection:** Manual entries mask overlapping provider hours. Later code runs win. Settlement
   (UEVM) beats real-time. Only `net_export` plants with EPİAŞ enabled read market values
   ([epias-collection.md](epias-collection.md)). Per configuration, period, product and day,
   use the latest complete publication by cutoff, else latest partial with readings (zeros
   count); withdrawn hours fall back to older same-kind readings, then real-time or gap.
   EPİAŞ readings prevent new [link approvals](plant-links.md). Previously approved hours
   still count in forecasts, comparison and exports. V5 ranks settlement, linked, real-time.
   The newest covering decision for that basis wins. Each grant needs one complete hour
   or four quarters. Withdrawals, incomplete revisions, excess power and solar night output
   leave gaps. Pin decisions, cutoff and grant counters. Recheck under grant locks.
   Dispatch opens equipment periods within 2% of confirmed AC. Otherwise require confirmation.
   Disconnecting preserves history until purge. Detection, prices and settled scoring ignore links.
2. **Manual edits:** saves append actor-named revisions in the active code run; removals
   append reversions revealing earlier entries, meter readings or gaps. Edits accept aligned
   15-, 30- and 60-minute plant-local intervals, enforce `hourly_step`, store exact MWh
   decimals and require confirmation above ceiling × `PLAUSIBLE_CAPACITY_FACTOR`.
3. **File imports:** workspace admins upload CSV, `.txt` or `.xlsx` (support needs editing).
   Pre-approval uploads validate against declared details without saving (`MOST_WAITING_FILES`
   per workspace); after approval, the confirmed file re-reads under approved details and
   invalidates the prior confirmation (returning to human review or refusal) if any new
   question, displayed warning, different unit or extra refused row appears
   (`production_import_analysis.py`, `production_import_runtime.py`).
   `production_import_clock.py` checks clearest monthly days (`daylight_sample`) against
   clear-sky output to refuse clock-shifted files; `reading_checks.py` refuses frozen daylight
   runs, spikes and over-ceiling values without masking meters. Light and temperature columns
   import via `sensor_readings.py`.
4. **Downloads:** browser exports keep storage scale in `display_units` so production files
   re-upload unchanged. Single-plant server exports (`plant_export.py`, `src/pyracast/xlsx/`)
   stream workbooks in plant-clock dates without provenance or internal IDs. Multi-plant
   portfolio CSV/XLSX (`portfolio_csv.py`, `portfolio_workbook.py`, `api/portfolio.py`) build
   in memory (`HttpResponse`) in the market timezone and include `plant.pk`.

## Must hold

- **Basis and code-run isolation:** entries belong to `(plant, basis)`; other-basis overlaps
  show read-only and never enter calculations. Shared-code peers never alter each other's
  readings or entries. Basis or run changes block writes and invalidate
  [change requests](change-requests.md).
- **Partial-hour coverage (`production_partial_hour_coverage`):** edits, removals, proposals
  and imports may never leave an earlier entry or provider reading partially masked. Removals
  that would break coverage must preview and remove all enclosing-hour entries together.
- **Staleness and replay:** edits name the shown revision; removals name
  `expected_revert_token`; file confirmation names the review version and rechecks each day
  group (stopping on mismatch while keeping saved days). Forecasts consume only complete valid
  UTC hours (`complete_utc_hours_v3`); grid reads sum complete finer intervals and refuse finer
  grids.

## Check

`check_stored_readings` audits earlier uploads (`--apply` marks faulty rows).
