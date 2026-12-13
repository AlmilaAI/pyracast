# Production values

Measured production and its CSV files: `src/pyracast/plants/` owns the values, `web/src/lib/csv.ts` the files.

## Which value counts
- Entered values belong to their code run (`PlantConfiguration.code_run`): a current entered value of the active
  code run hides overlapping provider meter hours of its own configuration; an eligible pre-meter entry
  (`code_run == 0`) counts where the active run has no non-reverted entry, masks provider hours across
  configurations and is overridden by new corrections under the run (never superseded across runs, which the
  database refuses). Values of another code run never count or block edits.
- Otherwise, only for a `net_export` meter basis with an enabled EPİAŞ connection, provider readings (both
  realtime and settlement) come only from the current meter period, with settlement (UEVM) winning over
  real-time; a renumbered ID of the same code hides older provider readings until backfill completes while
  keeping entered values.
- Of the answers stored for one meter day and kind, the newest that carries a reading counts; an answer
  without one is kept as a record of the attempt and never hides an earlier reading, while a later answer
  with readings, zeros included, replaces it (`src/pyracast/plants/measurements.py`).
- A recorded outage marks an overlapped valid value as an outage.
- Production views and calibration read the current code run's configuration values (plus run 0 where the run
  has none); the morning meter reader merges configurations in revision order (so a newer configuration's reading
  wins) with provider readings of the current meter period (`src/pyracast/plants/measurements.py`).

## Entering and correcting values
- Every save appends a revision that records the acting user and never changes a stored one. Removing an
  entered value writes a reverted revision, so the interval falls back to any eligible pre-meter entry, the meter
  reading or missing.
- A change names the revision it was made from; any other current revision refuses the whole batch. Removing an
  entered value also names its displayed post-undo outcome token (`expected_revert_token`), refusing the batch
  if the underlying post-undo effective outcome changed while preserving replay of an already-applied direct
  write. Multi-row batches that include removals preview their combined post-undo outcomes and tokens from one
  snapshot before submission. A retry of an applied direct batch answers as the first call did, and a batch
  mixing applied and new changes is refused; new member change requests require each submitted revision to stay
  current and removable while exact proposal retries return the original request by idempotency key.
- Mean power above `pyracast.plants.production_changes.PLAUSIBLE_CAPACITY_FACTOR` times the power ceiling
  needs confirming.
- CSV import previews from one snapshot without row locks, then commits the revisions it returned through the
  same write path. The preview drops rows equal to the meter reading shown for their slot, so a downloaded day
  imported again never turns readings into entered values. kWh becomes MWh by shifting the decimal text, not
  the float.
- The `import_production` command is a separate insert-only writer without revision, day-span or plausibility
  checks; it accepts an overlap only as an exact duplicate and needs Solcast estimated actuals covering each
  row.

## CSV download
- Files are built in the browser from what the screen holds (no request, no audit) as an explicit column list in
  the plant's `display_units` (`Actual (kWh)`/`Actual (MWh)` for production so downloaded files re-import cleanly);
  never add provenance, internal ids or Solcast data. A text cell starting with `=`, `+`, `-` or `@` that is
  not a plain signed number gets one apostrophe against formulas; the import removes exactly that one.
