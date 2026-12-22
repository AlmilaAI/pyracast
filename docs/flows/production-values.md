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
  outages mark overlapping valid readings.
- Per configuration, period, product and day, use the latest complete publication by cutoff, else
  latest partial with readings (including zeros). Editions combine only on withdrawn hours (eligible
  same-kind answers, then real-time or gap; identical rereads never restore them).
- Corrections show originals' intervals, values, sources and provisional status (plus quality in the
  API); snapshot IDs, acquisition/availability times, payloads and digests stay private.
- Production, calibration, outage detection and new forecasts share v4 policy; replay keeps pinned
  publications and recorded policies (v2/v3).

## Entering and correcting values

- Saves append actor-named revisions; removals append reversions revealing pre-meter entries, meter
  readings or gaps. Basis or run changes block writes and invalidate proposals
  ([change-requests.md](change-requests.md)).
- Changes name the current revision and removals name `expected_revert_token`; stale revisions,
  changed outcomes or mixed applied/new batches fail while applied batches replay. Mean power above
  ceiling × `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.
- Edits and proposals parse exact decimals, enforce `hourly_step` in MWh (exempting untouched energy
  on quality-only edits, replays and approvals), refuse `>= 1e9` MWh and store `numeric(15,6)` MWh
  (1 Wh, half away from zero; `-0` → `0`). Editors prefill at least `hourly_decimals` up to storage
  scale (never rounding), send typed values unrounded and keep untouched MWh verbatim.
- Edits and proposals accept plant-local aligned 15-, 30- and 60-minute intervals (never crossing
  midnight); removals skip alignment for legacy off-grid entries.
- Edits, removals, previews, proposals and imports never leave a pre-meter (`code_run == 0`) or
  provider reading partially masked (`production_partial_hour_coverage`). When single removal breaks
  coverage in an hour with multiple removable entries, admins and viewers get grouped removal for
  all of them by actual count (any lengths, even with gaps), previewing restored values first.
- Native reads return stored 15-minute intervals and gaps, inferring an empty day's cadence from a
  bounded lookback of newest snapshot days and manual heads (default 60). Grid reads accept 15, 30
  or 60 minutes (default 60), sum complete finer intervals without splitting and refuse finer grids
  than effective rows. Quarter-hour days group under closed read-only hour rows; hourly plants
  render flat.

## File imports

- Workspace admins upload one CSV or `.xlsx` per plant (read whole); support reviews and downloads
  refused rows during a visit, or uploads/changes when editing is granted.
- Times are plant-local (offsets distinguish repeated hours); midnight-ending intervals belong to the
  prior day. Semicolon CSV and Excel text accept commas and unambiguous points (`0.250`), refusing
  `12.345`. Numeric Excel cells use shortest double text; CSV/text keep written decimals. Energy or
  mean power converts to `numeric(15,6)` MWh.
- Only a unique capacity match preselects; low-output columns keep their unit; single time columns
  need a start/end choice. Conflicting meter points stop import; EN/TR exports keep status and source;
  mixed statuses fail.
- Each day uses dated capacity (zero export ceiling stops export imports) and refuses well-covered
  solar days shifted by ≥1 hour. For panels, valid night readings and daytime negatives within 0.5% of
  ceiling zero; frozen daylight readings become invalid, allowing for clipping. A constant reading below
  0.5% of AC capacity stays as measured (the plant stood still, `standing.py`) unless the same value also
  holds through a night and over two daylight hours on both sides of it (a stopped logger).
- Confirmation names the review version. Each day group rechecks configuration, code run, capacity,
  readings and hidden protected rows under the coverage rule; chunk mismatches roll back and stop
  (`revisions_changed`). Progress survives requeues and page close; stopping confirms and keeps saved
  days.
- One immutable `ProductionImport` links revisions; equal energy and quality keep source; repeated
  files replay by plant and digest. Length changes must fully cover displaced entries, pre-meter and
  provider readings; absent intervals stay gaps and refused rows can leave incomplete hours.
- Files require one interval length (15, 30 or 60 minutes); incomplete hours contribute nothing to
  totals. Forecasts use complete contiguous valid UTC hours (`complete_utc_hours_v3`).

## Download

- The browser writes `.xlsx` (`web/src/lib/exports.ts`, `web/src/lib/workbook.ts`) in `display_units`.
  Production cells keep storage scale (3 kWh or 6 MWh decimals, half away from zero) and show
  `hourly_decimals`; files with one interval length upload back unchanged. Gaps are skipped.
- Times are plant-clock date cells; around a clock change their number format names the offset, which
  the upload reads.
- Omit provenance, internal ids and Solcast data.
- Refused-rows downloads include stable reason codes and translated headings and reasons.
