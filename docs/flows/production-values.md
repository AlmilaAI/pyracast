# Production values

`src/pyracast/plants/` owns entered values, file imports and downloads.

## Which value counts

- Entries belong to a plant, basis and code run; re-approval keeps edits and readings (including
  half-hour pairs across configurations). Other runs neither count nor block edits; other-basis
  overlaps show read-only by basis name and never enter calculations.
- Active entries mask overlapping provider hours, including same-basis pre-meter entries (`code_run == 0`)
  where the active run lacks one. Code-run replacements exclude earlier pre-meter entries; first
  connection and renumbering keep them. Corrections never supersede across runs or bases.
- Only `net_export` with EPİAŞ enabled uses provider readings ([epias-collection.md](epias-collection.md)),
  applying cutoff, matching snapshot/job and delivery floor (latest of production start,
  subscription floor and replacement); issues and replays pin equal-timestamp evidence.
  Shared-code peers never alter readings, entries or training. Settlement (UEVM) outranks real-time;
  outages mark overlapping valid readings, a planned one only those without production.
- Per configuration, period, product and day, use the latest complete publication by cutoff, else
  latest partial with readings (including zeros). Editions combine only on withdrawn hours (eligible
  same-kind answers, then real-time or gap; identical rereads never restore them).
- Corrections show originals' intervals, values, sources and provisional status (plus quality in the
  API); snapshot IDs, acquisition/availability times, payloads and digests stay private.
- All readers share v4 policy; replay keeps pinned publications and recorded policies (v2/v3).

## Entering and correcting values

- Saves append actor-named revisions; removals append reversions revealing pre-meter entries, meter
  readings or gaps. Basis or run changes block writes and invalidate proposals
  ([change-requests.md](change-requests.md)).
- Changes name the current revision and removals name `expected_revert_token`; stale or mixed
  batches fail while applied batches replay. Mean power above ceiling × `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.
- Edits and proposals parse exact decimals, enforce `hourly_step` in MWh (exempting untouched energy
  on quality-only edits, replays and approvals), refuse `>= 1e9` MWh and store `numeric(15,6)` MWh
  (1 Wh, half away from zero; `-0` → `0`). Editors never round
  stored or typed values.
- Edits and proposals accept plant-local aligned 15-, 30- and 60-minute intervals (never crossing
  midnight); removals skip alignment for legacy off-grid entries.
- Edits, removals, previews, proposals and imports never leave a pre-meter (`code_run == 0`) or
  provider reading partially masked (`production_partial_hour_coverage`). Where single removal would
  break an hour's coverage, admins and viewers remove all its entries together after a preview.
- Native reads return stored intervals and gaps, inferring an empty day's cadence from recent data.
  Grid reads sum complete finer intervals and refuse finer grids than effective rows.

## File imports

- Workspace admins upload one CSV or `.xlsx` per plant; support reviews and downloads refused rows
  during a visit, or uploads when editing is granted.
- Times are plant-local (offsets distinguish repeated hours); midnight-ending intervals belong to the
  prior day. Semicolon CSV and Excel text accept commas and unambiguous points (`0.250`), refusing
  `12.345`. Energy or mean power converts to `numeric(15,6)` MWh.
- Only a unique capacity match preselects; low-output columns keep their unit; single time columns
  need a start/end choice. Conflicting meter points stop import; EN/TR exports keep status and source;
  mixed statuses fail.
- Each day uses dated capacity (zero export ceiling stops export imports) and refuses well-covered
  solar days shifted by ≥1 hour. For panels, night readings and daytime negatives within 0.5% of ceiling
  become zero.
- `reading_checks.py` marks readings above 110% of the ceiling, lone spikes and frozen daylight values
  invalid; the review names each kind with its days, and days without production, which stay valid. A
  value held below 0.5% of AC capacity is a standing plant unless it spans a night (stopped logger).
  `check_stored_readings` counts earlier uploads by the same rule; `--apply` marks them.
- Confirmation names the review version. Each day group rechecks configuration, code run, capacity,
  readings and hidden protected rows under the coverage rule; mismatches stop (`revisions_changed`).
  Progress survives requeues; stopping keeps saved days.
- One `ProductionImport` links revisions; equal values keep source; repeated files replay by digest.
  Length changes must fully cover displaced entries, pre-meter and provider readings; absent
  intervals stay gaps.
- Production has one interval length (15, 30 or 60 minutes); incomplete hours contribute nothing to
  totals. Forecasts use complete valid UTC hours (`complete_utc_hours_v3`).
- Light and panel temperature columns are kept at their own step (`sensor_readings.py`); values, not
  headings, decide W or kW. Suspect readings are marked, never dropped; later files replace what they
  measure. A file saved before sensors were read adds only those when uploaded again.

## Download

- The browser writes value `.xlsx` files (`web/src/lib/exports.ts`, `web/src/lib/workbook.ts`) in `display_units`.
  Production cells keep storage scale (3 kWh or 6 MWh decimals, half away from zero) and show
  `hourly_decimals`; files with one interval length upload back unchanged. Gaps are skipped.
- Times are plant-clock date cells; around a clock change their number format names the offset.
- Omit provenance, internal ids and Solcast data.
- The server writes the refused-rows `.xlsx`: translated headings and reasons, no internal codes.
