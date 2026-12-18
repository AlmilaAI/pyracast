# Production values

The plants application owns entered values and file imports.

## Which value counts

- Entries belong to a plant, basis and code run; re-approval preserves edits and readings, including
  half-hour pairs across configurations. Other runs neither count nor block edits. Other-basis overlaps
  appear read-only by basis name and never enter calculations.
- Current entries mask overlapping provider hours, including same-basis pre-meter entries (`code_run == 0`)
  where the active run lacks one. Local replacements starting a code run exclude earlier pre-meter
  intervals; first connection and same-code renumbering keep them. Corrections never supersede across
  runs or bases.
- Only `net_export` with EPİAŞ enabled uses provider readings. Cutoff-known meter period and evidence
  apply; snapshot and job must match. Delivery starts at the later of production start, frozen
  subscription floor and any code-run replacement boundary. Issues and replays use the last
  cutoff-known code run, pinning
  equal-timestamp evidence. Settlement (UEVM) outranks real-time; renumbering hides prior meter periods
  until backfill while keeping entries.
- Per configuration, meter period, product and day, use the latest complete publication by cutoff,
  else the latest partial with readings (including zeros). Keep all attempts; outages mark overlapping
  valid readings.
- Never combine editions except withdrawn hours. After withdrawal recording, affected hours use
  earlier eligible same-kind answers, then real-time or a gap. Identical rereads cannot restore
  withdrawn hours; repair checks each withdrawal once per period.
- Corrections show originals' intervals, values, sources and provisional status; the API includes
  quality. Snapshot IDs, acquisition/availability times, payloads and digests stay private.
- Production, calibration, outage detection and new forecasts share v4 policy; replay keeps pinned
  publications and recorded policies (v2, v3).

## Entering and correcting values

- Saves append revisions naming the actor. Removals append reversions revealing eligible pre-meter
  entries, meter readings or gaps. Re-approval preserves writes and pending proposals; changing basis
  or run blocks writes and invalidates proposals.
- Changes name the current revision; removals also name the post-undo outcome (`expected_revert_token`).
  Preview combined removals from one snapshot. Stale revisions or changed outcomes refuse the batch;
  applied batches replay their original answer; mixing applied and new changes fails. New member
  proposals require current, removable revisions; exact retries return the original by idempotency key.
- Mean power above the ceiling times `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.

## File imports

- A workspace administrator uploads one CSV or Excel (.xlsx) file per plant at a time; the worker
  reads it completely before writing. Times must match plant-local time; explicit matching offsets
  distinguish repeated hours. Semicolon CSV and Excel text accept decimal commas and unambiguous
  decimal points like `0.250`, refusing `12.345` because the point could group thousands.
  Numeric Excel cells keep their value. Interval energy or mean power converts to MWh at
  entered-value precision.
  Only a unique capacity match is preselected. A low-output column can keep its named unit
  without matching. A single time column requires a start or end choice even without a numeric
  example. Review then shows the inclusive plant-local date range, including gaps. Intervals
  ending at midnight belong to the preceding day.
  A conflicting meter point stops import.
  English and Turkish exports preserve status and source. Mixed statuses in one row are refused.
- Support can review imports and download refused rows during a visit. Choosing files and changing
  imports require editing enabled.
- Each local day uses dated capacity. Zero permitted export throughout stops export imports. On
  well-covered solar days a baseline-adjusted check refuses a median shift of at least an hour in
  raw readings. For panels alone, valid night readings become zero before plausibility checks.
  Daytime negatives within 0.5% of the interval ceiling become zero. Frozen readings become invalid
  only in daylight, allowing for clipping.
- Confirmation names the review version. Before each local-day group the worker rechecks
  configuration, code run, capacity and reviewed readings. Entered-value writes and cursor advance
  commit together. The table warns about edits during review and import. Progress retains
  processed days across requeues. Work continues after the page closes. Stopping a running
  import requires confirmation and keeps saved days.
- One immutable `ProductionImport` links all revisions. Matching energy and quality preserve the
  existing source. Repeating a successful file returns the result by plant and digest. Changing
  interval length requires complete coverage of displaced entries, pre-meter values and provider
  readings. Absent intervals remain gaps. Refused rows can leave hours incomplete.
- Files accept 15, 30 or 60 minutes. Correct quarters by re-importing. Manual edits and proposals
  accept halves and hours. The table groups quarters. Incomplete clock hours contribute no partial
  energy to day totals. New forecasts count only complete, contiguous valid UTC hours
  (`complete_utc_hours_v3`).

## CSV download

- The browser exports selected columns from screen data without a request or audit, using plant
  `display_units` (`Actual (kWh)` or `Actual (MWh)`). Omit provenance, internal ids and Solcast data.
  Guard text starting with `=`, `+`, `-` or `@` with one apostrophe unless it is a plain signed number.
  Import removes exactly that apostrophe.
- The refused-rows download includes stable reason codes and translates headings and reasons into
  the reader's language.
