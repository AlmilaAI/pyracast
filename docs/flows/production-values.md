# Production values

Measured production and its CSV files: `src/pyracast/plants/` owns the values, `web/src/lib/csv.ts` the files.

## Which value counts
- Entered values belong to their plant, measurement basis (`ProductionObservation.measurement_basis`), and
  code run (`PlantConfiguration.code_run`), not to a single technical configuration. Re-approving a plant
  without changing its measurement basis or code run keeps every entered value active, editable and read by
  the same rule across the production screen, calibration, outage detection and the forecast method (including
  half-hour pairs saved across re-approvals of the same basis and run).
- A current entered value of the active basis and code run hides overlapping provider meter hours; an eligible
  pre-meter entry (`code_run == 0`) on the same basis counts where the active run has no non-reverted entry,
  masks provider hours and is overridden by new corrections under the run (never superseded across runs or
  across bases, which the database refuses). Values of another code run never count or block edits; values
  of another measurement basis stay stored and appear read-only beside their overlapping intervals under that
  basis's name, never entering totals, edits, calibration, outage detection or forecast training.
- Otherwise, only when the plant's current measurement basis is `net_export` with an enabled EPİAŞ connection,
  provider readings (both realtime and settlement) come only from the current meter period, with settlement
  (UEVM) winning over real-time; a renumbered ID of the same code hides older provider readings until backfill
  completes while keeping entered values. Switching away from `net_export` stops EPİAŞ readings from entering
  totals, training, scores or eligibility checks even if an old connection remains enabled.
- Of the answers stored for one meter day and kind, the newest that carries a reading counts; an answer
  without one is kept as a record of the attempt and never hides an earlier reading, while a later answer
  with readings, zeros included, replaces it (`src/pyracast/plants/measurements.py`).
- A recorded outage marks an overlapped valid value as an outage.
- Production views, calibration, outage detection and new forecast runs share one manual-observation reader
  rule (`src/pyracast/plants/observations.py`, `MEASUREMENT_POLICY` v3), while recorded legacy forecast issues
  and calibration runs keep their pinned v2 selection rule for replay (`src/pyracast/plants/measurements.py`).

## Entering and correcting values
- Every save appends a revision that records the acting user and never changes a stored one. Removing an
  entered value writes a reverted revision, so the interval falls back to any eligible pre-meter entry, the meter
  reading or missing. A write against an earlier configuration of the same measurement basis and code run
  resolves to the current configuration; a basis or code-run change refuses the write.
- A change names the revision it was made from; any other current revision refuses the whole batch. Removing an
  entered value also names its displayed post-undo outcome token (`expected_revert_token`), refusing the batch
  if the underlying post-undo effective outcome changed while preserving replay of an already-applied direct
  write. Multi-row batches that include removals preview their combined post-undo outcomes and tokens from one
  snapshot before submission. A retry of an applied direct batch answers as the first call did, and a batch
  mixing applied and new changes is refused; new member change requests require each submitted revision to stay
  current and removable while exact proposal retries return the original request by idempotency key. Pending
  production change requests stay approvable across same-basis, same-code-run re-approvals and are refused or
  invalidated when the basis or code run changes.
- Mean power above `pyracast.plants.production_changes.PLAUSIBLE_CAPACITY_FACTOR` times the power ceiling
  needs confirming.
- CSV import previews from one snapshot without row locks, mints an `import_key` per preview (reusing
  an unconfirmed commit's key on identical re-previews) and commits the revisions it returned through the same write path,
  recording an immutable `ProductionImport` provenance row keyed by `(plant, import_key)` when new observations
  are written and linking every created observation to it.
  The preview drops rows equal to the meter reading shown for their slot, so a downloaded day imported again
  never turns readings into entered values. kWh becomes MWh by shifting the decimal text, not the float.
- The `import_production` command is a separate insert-only writer without revision, day-span or plausibility
  checks; it hashes the uploaded file, records a `ProductionImport` provenance row when new observations are
  created, accepts an overlap on the same basis and code run only as an exact duplicate and needs Solcast
  estimated actuals covering each row. The database can store 15-minute intervals ahead of bulk meter history
  imports, while current writers accept only 30-minute and 60-minute intervals.

## CSV download
- Files are built in the browser from what the screen holds (no request, no audit) as an explicit column list in
  the plant's `display_units` (`Actual (kWh)`/`Actual (MWh)` for production so downloaded files re-import cleanly);
  never add provenance, internal ids or Solcast data. A text cell starting with `=`, `+`, `-` or `@` that is
  not a plain signed number gets one apostrophe against formulas; the import removes exactly that one.
