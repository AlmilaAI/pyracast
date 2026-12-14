# Production values

The plants application owns entered values and file imports. The browser creates CSV downloads.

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

## File imports
- A workspace administrator uploads one CSV or Excel (.xlsx) file at a time per plant. The background
  worker reads the entire file before any write. It uses plant-local times and converts interval energy
  or mean power to MWh at the precision of entered values. It asks for unresolved columns,
  timestamp edges or units before preparing the final review. A named meter point that conflicts
  with the plant stops the import. English and Turkish exports preserve their status and source.
  A row with mixed statuses is refused (`mixed_status`) so it cannot erase individual statuses.
- Each local day uses its dated capacity. Zero permitted export across the file stops an export
  import. On well-covered solar days a baseline-adjusted daylight check uses raw values and refuses
  a median shift of an hour or more. For panels alone, valid night readings become zero before
  plausibility checks. A negative daytime reading within 0.5% of the interval ceiling becomes zero.
  Frozen readings are marked invalid only in daylight, with a separate allowance for clipping.
- Confirmation names the reviewed version. The worker checks the configuration, code run, capacity and
  reviewed readings again before applying each group of local days through the entered-values path.
  Each committed group advances the cursor in the same transaction. A stopped import keeps completed
  groups. Its counts report what was saved.
- One immutable `ProductionImport` links all revisions from the file. Equal readings stay untouched.
  Uploading a successful file again returns its result by plant and file digest. Missing intervals stay
  missing. A different interval length replaces earlier entries only with complete coverage. This protects active entries, pre-meter values
  and provider readings alike.
- Files can supply 15, 30 or 60 minute intervals. Correct quarter hours by importing the file again.
  The production table groups quarters and reports incomplete coverage as missing. Manual edits and
  proposals accept half hours or hours. For new forecasts, `complete_utc_hours_v3` counts only complete
  UTC hours with contiguous readings. Replay retains the policy recorded with each issue.

## CSV download
- Files are built in the browser from what the screen holds (no request, no audit) as an explicit column list in
  the plant's `display_units` (`Actual (kWh)`/`Actual (MWh)` for production so downloaded files re-import cleanly);
  never add provenance, internal ids or Solcast data. A text cell starting with `=`, `+`, `-` or `@` that is
  not a plain signed number gets one apostrophe against formulas; the import removes exactly that one.
