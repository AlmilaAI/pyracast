# Production values

The plants application owns entered values and file imports.

## Which value counts

- Entered values belong to a plant, measurement basis and code run. Re-approval with both unchanged
  preserves edits and readings, including half-hour pairs spanning configurations. Other runs neither
  count nor block edits. Overlapping values from another basis appear read-only under that basis's
  name and never enter calculations.
- A current entry hides overlapping provider hours. A pre-meter entry (`code_run == 0`) on the same
  basis applies where the active run has no non-reverted entry. It also masks provider hours.
  Corrections take precedence without superseding revisions across runs or bases.
- Only `net_export` with an enabled EPİAŞ connection uses provider readings, including for training,
  scores and eligibility. Only the current meter period counts. Settlement (UEVM) outranks real-time.
  Renumbering the same code hides older provider readings until backfill, preserving entered values.
- For each meter day and kind, the newest answer carrying readings wins, including zeros.
  Empty attempts stay on record without hiding readings. An outage marks overlapping valid readings
  as outages.
- Each original meter reading under a correction shows its interval, value and source. Real-time
  originals are marked provisional. The API also returns the quality of each reading.
  Snapshot identifiers, acquisition and availability times, payloads and digests stay private.
- Production, calibration, outage detection and new forecasts share the v3 observation policy.
  Legacy forecast and calibration replay keeps the recorded policy.

## Entering and correcting values

- Each save appends a revision naming the actor. Removal appends a reversion, revealing an eligible
  pre-meter entry, a meter reading or a gap. Writes and pending proposals follow re-approvals with
  unchanged basis and run. Changing either blocks writes and invalidates pending proposals.
- Each change names the current revision. Removals also name the displayed outcome after undo
  (`expected_revert_token`). Preview combined removals from one snapshot. A stale revision or changed
  outcome refuses the batch. An applied batch replays its original answer. Mixing applied and new
  changes fails. New member proposals require current, removable revisions. Exact retries return the
  original proposal by idempotency key.
- Mean power above the ceiling times `PLAUSIBLE_CAPACITY_FACTOR` needs confirmation.

## File imports

- A workspace administrator uploads one CSV or Excel (.xlsx) file per plant at a time. The worker
  reads it all before writing. Times must match plant-local time. Explicit matching offsets can
  distinguish repeated hours. Semicolon CSV and Excel text accept decimal commas and unambiguous
  decimal points such as `0.250`. They refuse `12.345` because the point could group thousands.
  Numeric Excel cells keep their value. Interval energy or mean power converts to MWh at
  entered-value precision.
  Only a unique capacity match is preselected. A low-output column can keep its named unit
  without matching. A single time column requires a start or end choice even without a numeric
  example. Review then shows the inclusive plant-local date range, including gaps. Intervals
  ending at midnight belong to the preceding day.
  A conflicting meter point stops import.
  English and Turkish exports preserve status and source. Mixed statuses in one row are refused.
- Support can review imports and download refused rows during a visit. Choosing a file and changing
  an import require editing to be on.
- Each local day uses dated capacity. Zero permitted export throughout stops export imports. On
  well-covered solar days a baseline-adjusted check refuses a median shift of at least an hour in
  raw readings. For panels alone, valid night readings become zero before plausibility checks.
  Daytime negatives within 0.5% of the interval ceiling become zero. Frozen readings become invalid
  only in daylight, allowing for clipping.
- Confirmation names the review version. Before each group of local days the worker rechecks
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
