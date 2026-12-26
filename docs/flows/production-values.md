# Production values

`src/pyracast/plants/` owns entered values, file imports and downloads.

## Which value counts

- Entries belong to a plant and basis: re-approval and a corrected plant code keep them, while
  another code's readings never count. Other-basis overlaps show read-only and never enter
  calculations.
- Entries mask overlapping provider hours. Where code runs overlap, the later one counts.
  Corrections never supersede across runs or bases.
- Only `net_export` with EPİAŞ enabled uses provider readings ([epias-collection.md](epias-collection.md)),
  applying cutoff, matching snapshot/job and delivery floor; issues and replays pin equal-timestamp
  evidence.
  Shared-code peers never alter readings or entries. Settlement (UEVM) outranks real-time.
- Outages mark overlapping valid readings, a planned one only those without production; the production
  page leaves out partial losses.
- Per configuration, period, product and day, use the latest complete publication by cutoff, else
  latest partial with readings (including zeros). Withdrawn hours take the plant's older
  same-kind readings, then real-time or gap; identical rereads never restore them.
- All readers share one policy; replays keep the recorded one.

## Entering and correcting values

- Saves append actor-named revisions in the present code run, removals reversions in the run of
  the entry shown, revealing earlier runs' entries, meter readings or gaps. Basis or run changes block
  writes and invalidate proposals ([change-requests.md](change-requests.md)).
- Changes name the revision shown and removals name `expected_revert_token`; stale or mixed
  batches fail while applied batches replay. Mean power above ceiling × `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.
- Edits and proposals parse exact decimals, enforce `hourly_step` in MWh (exempting untouched energy
  on quality-only edits, replays and approvals), refuse `>= 1e9` MWh and store `numeric(15,6)` MWh
  (half away from zero; `-0` → `0`). Editors never round values.
- Edits and proposals accept plant-local aligned 15-, 30- and 60-minute intervals.
- Edits, removals, previews, proposals and imports never leave an earlier run's entry or
  a provider reading partially masked (`production_partial_hour_coverage`). Where one removal would
  break an hour's coverage, all its entries go together after a preview.
- Grid reads sum complete finer intervals and refuse finer grids.

## File imports

- Workspace admins upload one CSV, `.txt` or `.xlsx` per plant; support only reviews it during a visit
  unless editing is granted.
- A plant in its first review is read by its declared details (`configuration` stays empty) and
  saves nothing. Approval has the confirmed file read again under the approved details and saved,
  unless a question, warning, other unit or more refused rows wait for the person. At most
  `MOST_WAITING_FILES` wait per workspace.
- Single-cell lines above the headings are skipped.
- Times are plant-local (offsets distinguish repeated hours), in one column or a date beside its hour;
  midnight-ending intervals belong to the prior day. Text such as `1,234` needs other cells of its
  column to prove the decimal mark.
- Only a unique capacity match preselects; single time columns need a start/end choice. Conflicting
  meter points stop import.
- `production_import_clock.py` compares each month's clearest days with clear-sky output of the
  panels in force. Months shifted by about an hour are refused; with an unstated panel direction, a
  shift that a one-sided roof could cause only warns.
- Each day uses dated capacity (zero export ceiling stops export imports). For panels, night readings
  and daytime negatives within 0.5% of ceiling become zero.
- Readings that `reading_checks.py` faults are refused, never masking a meter: frozen daylight values;
  for panels alone power above 110% of the ceiling and lone spikes; with a battery or another source only
  power above ceiling × `PLAUSIBLE_CAPACITY_FACTOR`. A value held below 0.5% of AC capacity is a
  standing plant unless it spans a night.
  `check_stored_readings` counts earlier uploads; `--apply` marks them.
- Confirmation names the review version. Each day group rechecks configuration, code run, capacity
  and readings; mismatches stop the import and keep saved days.
- One `ProductionImport` links revisions. A repeated file joins the open import; a finished one is
  read again and writes only differences.
- Equal values keep their source and, without a status column, marks typed by hand. Finer saved
  values equal an hour within its rounding. Length changes must fully cover what they displace.
- Each day keeps its own step of 15, 30 or 60 minutes (`production_import_slots.py`). Steps mix within
  a day only where rows name their end; otherwise the file is refused, naming the day. Incomplete
  hours add nothing to totals; forecasts use complete valid UTC hours (`complete_utc_hours_v3`).
- Light and panel temperature columns keep their own steps (`sensor_readings.py`); values, not
  headings, decide W or kW. Suspect readings are marked; later files replace what they measure.

## Download

- Browser exports (`web/src/lib/exports.ts`, `web/src/lib/workbook.ts`) keep storage scale in
  `display_units` so production files re-upload unchanged; gaps are skipped.
- The server streams a multi-day plant workbook (`src/pyracast/plants/plant_export.py`,
  `plant_export_workbook.py`) through the shared workbook writer (`src/pyracast/xlsx/`).
- Times are plant-clock dates (offset shown at clock changes); omit provenance and internal ids.
