# Production values

Measured production and its CSV files: `src/pyracast/plants/` owns the values, `web/src/lib/csv.ts` the files.

## Which value counts
- An entered value of the current configuration wins and hides the whole meter hour it overlaps. Otherwise,
  only for a `net_export` meter basis with an enabled EPİAŞ connection, the settlement (UEVM) hour wins over
  real-time.
- Of the answers stored for one meter day and kind, the newest that carries a reading counts; an answer
  without one is kept as a record of the attempt and never hides an earlier reading, while a later answer
  with readings, zeros included, replaces it (`src/pyracast/plants/measurements.py`).
- A recorded outage marks an overlapped valid value as an outage.
- Production views and calibration count only the current configuration's values; the meter history of the
  forecast method merges every configuration, a newer one winning per hour
  (`src/pyracast/plants/measurements.py`).

## Entering and correcting values
- Every save appends a revision that records the acting user and never changes a stored one. Removing an
  entered value writes a reverted revision, so the interval falls back to the meter reading or to missing.
- A change names the revision it was made from; any other current revision refuses the whole batch. A retry of
  an applied batch answers as the first call did, and a batch mixing applied and new changes is refused.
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
- Files are built in the browser from what the screen holds (no request, no audit) as an explicit column list;
  never add provenance, internal ids or Solcast data. A text cell starting with `=`, `+`, `-` or `@` that is
  not a plain signed number gets one apostrophe against formulas; the import removes exactly that one.
