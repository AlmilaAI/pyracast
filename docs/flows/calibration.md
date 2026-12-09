# Calibration

One factor per plant that scales its Solcast reference transfer to metered production; the customer forecast
never reads it. `src/pyracast/plants/` owns it; what a fit claims is in [IRRADIANCE.md](../IRRADIANCE.md).

## Runs
- New evidence records a preparation request on the plant in the writer's transaction. Preparation runs after
  commit; if it fails, the write stands and the dispatcher retries later.
- A plant has at most one open run, and every writer of a run holds the plant lock. A run pins its inputs; the
  worker rebuilds them and supersedes the run if configuration, reference site, capacity, production source or
  outages changed. A configuration revision, a capacity save and the recycle bin supersede open runs.
- Preparation creates no run while an earlier run with equal inputs stands
  (`src/pyracast/plants/preparation.py`); that run counts only when its pins pass the current production
  identity, and a run without meter pins always passes.
- A pinned settlement snapshot is meter evidence only when a job of the meter period in force collected it,
  because a settlement ID may have named another meter before ([epias-collection.md](epias-collection.md));
  inputs take settlement readings only of the current meter period, other hours realtime readings.

## Selection and promotion
- Only a platform administrator selects a run or restores the baseline (commands in
  `src/pyracast/plants/management/commands/`, no customer screen); selecting turns promotion on, restoring
  off.
- Manual selection and automatic promotion share one blocker check, so a run fitted on outdated inputs or
  against another incumbent is never used. A selection belongs to a configuration: a new one starts
  uncalibrated.
- The plant's flag alone allows promotion, which needs fresh holdout days (newer than a calibrated
  incumbent's) and both errors better by the margins in `src/pyracast/plants/automation.py`. Switching it off
  keeps the selection.
- Promotion runs in a savepoint of the worker's final transaction; a failure keeps the run's status and is
  retried.
