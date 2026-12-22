# Calibration

One factor per plant that scales its stored Solcast archive to metered production; neither the customer
forecast nor outage detection reads it. Code: `src/pyracast/plants/`; what a fit claims:
[IRRADIANCE.md](../IRRADIANCE.md).

## Runs
- New evidence records a preparation request on the plant in the writer's transaction. Preparation runs after
  commit; if it fails, the write stands and the dispatcher retries later.
- A plant has at most one open run, and every writer of a run holds the plant lock. A run pins its inputs; the
  worker rebuilds them and supersedes the run if configuration, reference site, capacity, production source or
  outages changed. A configuration revision, a capacity save and the recycle bin supersede open runs.
- Preparation creates no run while an earlier run with equal inputs stands
  (`src/pyracast/plants/preparation.py`); that run counts only when its pins pass the current production
  identity, and a run without meter pins always passes.
- New calibration inputs read provider snapshots (realtime and settlement) of the current meter period and
  applicable entered values under [production-values.md](production-values.md). Check each pinned snapshot
  against the job, its collecting revision and the settlement evidence known at the decision. Unknown
  legacy evidence preserves matching historical readings. Pinned calibration evidence stays
  current across the current code run for both realtime and settlement, so a renumbered ID of the same code
  keeps an active calibration in force while another code, returning to a previous code or a handover takes it
  out of force ([epias-collection.md](epias-collection.md)).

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
