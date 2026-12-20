# Production values

The plants application owns entered values and file imports.

## Which value counts

- Entries belong to a plant, basis and code run; re-approval keeps edits and readings, including
  half-hour pairs across configurations. Other runs neither count nor block edits. Other-basis
  overlaps show read-only by basis name and never enter calculations.
- Current entries mask overlapping provider hours, including same-basis pre-meter entries (`code_run == 0`)
  where the active run lacks one. Replacements starting a code run exclude earlier pre-meter
  intervals; first connection and same-code renumbering keep them. Corrections never supersede across
  runs or bases.
- Only `net_export` with EPİAŞ enabled uses provider readings. Cutoff-known period and evidence apply;
  snapshot and job must match. Delivery starts at the later of production start, subscription floor
  and code-run replacement. Issues and replays use the last cutoff-known run, pinning equal-timestamp
  evidence. Shared-code peers cannot alter readings, entries or training. Settlement (UEVM) outranks
  real-time; renumbering hides prior periods until backfill and keeps entries.
- Per configuration, period, product and day, use the latest complete publication by cutoff, else
  latest partial with readings (including zeros). Keep all attempts; outages mark overlapping valid
  readings.
- Never combine editions except withdrawn hours. From withdrawal, affected hours use eligible
  same-kind answers, then real-time or a gap. Identical rereads cannot restore withdrawn hours;
  repair checks each withdrawal once per period.
- Corrections show originals' intervals, values, sources and provisional status; the API includes
  quality. Snapshot IDs, acquisition/availability times, payloads and digests stay private.
- Production, calibration, outage detection and new forecasts share v4 policy; replay keeps pinned
  publications and recorded policies (v2/v3).

## Entering and correcting values

- Saves append revisions naming the actor. Removals append reversions revealing eligible pre-meter
  entries, meter readings or gaps. Re-approval preserves writes and pending proposals; changing basis
  or run blocks writes and invalidates proposals.
- Changes name the current revision; removals also name the post-undo outcome (`expected_revert_token`).
  Preview combined removals from one snapshot. Stale revisions or changed outcomes refuse the batch;
  applied batches replay their original answer; mixing applied and new changes fails. New member
  proposals require current, removable revisions; exact retries return the original by idempotency key.
- Mean power above the ceiling times `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.
- Manual edits and proposals parse exact decimals, enforce `hourly_step` in MWh regardless of unit
  (exempting untouched energy on quality-only edits, replays and approvals), refuse `>= 1e9` MWh and store
  `numeric(15,6)` MWh (1 Wh, half away from zero; `-0` → `0`). The editor shows fixed `hourly_decimals`,
  sends typed values unrounded and keeps untouched MWh verbatim on quality-only edits.

## File imports

- Workspace admins upload one CSV or `.xlsx` per plant; the worker reads it whole first. Times use
  plant-local time; explicit offsets distinguish repeated hours. Semicolon CSV and Excel text accept decimal
  commas and unambiguous points (`0.250`), refusing `12.345`. Numeric Excel cells keep their value. Energy or
  mean power converts from exact decimals to `numeric(15,6)` MWh (1 Wh, half away from zero; `-0` → `0`). Only
  a unique capacity match preselects; low-output columns keep their unit; single time columns require a
  start/end choice. Review shows the inclusive local date
  range with gaps; midnight-ending intervals belong to the prior day. Conflicting meter points stop import.
  EN/TR exports preserve status and source; mixed statuses fail.
- Support can review imports and download refused rows during a visit; editing enabled is required to upload
  or change imports.
- Each local day uses dated capacity; zero permitted export stops export imports. Well-covered solar days
  refuse median raw-reading shifts of an hour or more. For panels alone, valid night readings zero before
  plausibility checks; daytime negatives within 0.5% of the ceiling zero; frozen daylight readings become
  invalid, allowing for clipping.
- Confirmation names the review version. Before each day group the worker rechecks configuration, code run,
  capacity and readings; writes and cursor advance commit together. The table warns during review and import.
  Progress survives requeues and page close; stopping requires confirmation and keeps saved days.
- One immutable `ProductionImport` links revisions. Matching energy and quality keep the source; repeating a
  file returns the result by plant and digest. Interval-length changes require full coverage of displaced
  entries, pre-meter and provider readings. Absent intervals stay gaps; refused rows can leave incomplete hours.
- Files accept 15, 30 or 60 minutes (correct quarters by re-importing); manual edits and proposals accept halves
  and hours. The table groups quarters; incomplete hours contribute nothing to totals. New forecasts use
  complete contiguous valid UTC hours (`complete_utc_hours_v3`).

## CSV download

- The browser exports screen columns without a request or audit using `display_units` (`Actual (kWh)` /
  `Actual (MWh)`). Intervals round half away from zero at storage scale (3 kWh or 6 MWh decimals), written
  without trailing zeros as unquoted `.`-decimal numbers so re-uploads keep 1 Wh readings. Omit provenance,
  internal ids and Solcast data. Guard leading `=`, `+`, `-` or `@` with one apostrophe unless it is a plain
  signed number; import strips it.
- Refused-rows downloads include stable reason codes and translated headings and reasons.
