# Production values

`src/pyracast/plants/` owns entered values, file imports and downloads.

## Which value counts

- Entries belong to a plant and basis: re-approval and a corrected plant code keep them, while
  another code's readings never count. Other-basis overlaps show read-only and never enter
  calculations.
- Entries mask overlapping provider hours. Each keeps its code run; where runs overlap, the later
  one counts. Corrections never supersede across runs or bases.
- Only `net_export` with EPİAŞ enabled uses provider readings ([epias-collection.md](epias-collection.md)),
  applying cutoff, matching snapshot/job and delivery floor; issues and replays pin equal-timestamp
  evidence.
  Shared-code peers never alter readings, entries or training. Settlement (UEVM) outranks real-time.
- Outages mark overlapping valid readings, a planned one only those without production; the production
  page leaves out partial losses.
- Per configuration, period, product and day, use the latest complete publication by cutoff, else
  latest partial with readings (including zeros). Editions combine only on withdrawn hours (eligible
  same-kind answers, then real-time or gap; identical rereads never restore them).
- Corrections show originals' intervals, values, sources and provisional status, never snapshot
  details.
- All readers share one policy; replays keep the recorded one.

## Entering and correcting values

- Saves append actor-named revisions; removals append reversions revealing earlier runs' entries, meter
  readings or gaps. Basis or run changes block writes and invalidate proposals
  ([change-requests.md](change-requests.md)).
- Changes name the current revision and removals name `expected_revert_token`; stale or mixed
  batches fail while applied batches replay. Mean power above ceiling × `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.
- Edits and proposals parse exact decimals, enforce `hourly_step` in MWh (exempting untouched energy
  on quality-only edits, replays and approvals), refuse `>= 1e9` MWh and store `numeric(15,6)` MWh
  (half away from zero; `-0` → `0`). Editors never round values.
- Edits and proposals accept plant-local aligned 15-, 30- and 60-minute intervals;
  removals skip alignment for legacy off-grid entries.
- Edits, removals, previews, proposals and imports never leave an earlier run's entry or
  a provider reading partially masked (`production_partial_hour_coverage`). Where single removal would
  break an hour's coverage, admins and viewers remove all its entries together after a preview.
- Native reads return stored intervals and gaps, inferring an empty day's cadence from recent data;
  grid reads sum complete finer intervals and refuse finer grids.

## File imports

- Workspace admins upload one CSV or `.xlsx` per plant; support only reviews it during a visit
  unless editing is granted.
- Times are plant-local (offsets distinguish repeated hours), in one column or a date beside its hour;
  midnight-ending intervals belong to the prior day. Text such as `1,234` is refused unless other
  cells of its column prove the decimal mark.
- Only a unique capacity match preselects; single time columns need a start/end choice. Conflicting
  meter points stop import.
- `production_import_clock.py` compares each month's clearest days with clear-sky output of the
  panels in force. Months shifted by about an hour are refused; with an unstated panel direction, a
  shift that a one-sided roof could cause only warns.
- Each day uses dated capacity (zero export ceiling stops export imports). For panels, night readings
  and daytime negatives within 0.5% of ceiling become zero.
- Readings that `reading_checks.py` faults (for panels above 110% of the ceiling or lone spikes; frozen
  daylight values) are refused, never masking a meter. A value held below 0.5% of AC capacity is a
  standing plant unless it spans a night.
  `check_stored_readings` counts earlier uploads; `--apply` marks them.
- Confirmation names the review version. Each day group rechecks configuration, code run, capacity,
  readings and hidden protected rows; mismatches stop (`revisions_changed`). Requeues and stopping
  keep saved days.
- One `ProductionImport` links revisions. A repeated file joins the open import; a finished one is
  read again and writes only differences.
- Equal values keep their source and, without a status column, marks typed by hand. Finer saved
  values equal an hour within half of the file's last written digit plus 0.5 Wh for each value.
  Length changes must fully cover displaced entries and provider readings.
- Each day keeps its own step of 15, 30 or 60 minutes (`production_import_slots.py`). Steps mix within
  a day only where rows name their end; otherwise the file is refused, naming the day. Incomplete
  hours add nothing to totals; forecasts use complete valid UTC hours (`complete_utc_hours_v3`).
- Light and panel temperature columns keep their own steps (`sensor_readings.py`); values, not
  headings, decide W or kW. Suspect readings are marked; later files replace what they measure.

## Download

- The browser writes value `.xlsx` files (`web/src/lib/exports.ts`, `web/src/lib/workbook.ts`) in `display_units`.
  Production cells keep storage scale (3 kWh or 6 MWh decimals, half away from zero) and show
  `hourly_decimals`; files upload back unchanged.
  Gaps are skipped.
- Times are plant-clock date cells; around a clock change their number format names the offset.
- Omit provenance, internal ids and Solcast data.
- The server writes the refused-rows `.xlsx` with translated reasons.
