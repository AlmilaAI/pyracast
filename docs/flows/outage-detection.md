# Outage detection

Possible outages found from measured production (`src/pyracast/method_forecasts/outage_runtime.py`,
`src/pyracast/method_forecasts/outage_reference_runtime.py`, `src/pyracast/plants/outage_signals.py`);
whole-plant stops are in [full-stops.md](full-stops.md), recording and review in
[outage-management.md](outage-management.md).

- Detection finds stops and lasting derating and skips hours near the export ceiling, so a small loss or one
  only at the ceiling is never found; record those by hand.
- Detection establishes a reference automatically for the plant's configuration and meter: Solcast estimated
  actuals or Open-Meteo satellite horizontal radiation (from its archive start, inside the area in
  `src/pyracast/method_forecasts/outage_sources.py`). A plant whose rows share one single-axis array
  (`single_axis_for_reference`) turns that radiation into the tracker plane; every other layout stays
  horizontal.
- Bound plants use `paired_holdout_v1` unchanged (never falling back to single-source), gathering satellite
  history only once Solcast fits and covers a holdout, starting at `max(first_solcast_day, archive_start)`.
  Unbound plants use `single_source_holdout_v1` on satellite radiation (WAPE `<= 0.15`, median daily ratio
  in `[0.85, 1.15]`), and horizontal transfer additionally requires two passing local calendar quarters two
  apart so seasonal tilt drift is bounded.
- Missing satellite GHI is gathered in `<= 11`-day batches (capped at 40 attempts per plant per UTC day
  across build and replay, using non-operations backfill room and yielding to morning forecasts), cached on
  the scan for the first replay and pruned once caught up through yesterday. Unresolved plants persist their
  scoped reason (`fit_not_established`, `paired_inconsistent_weeks`, `single_source_accuracy_refused`,
  `single_source_seasonal_refused`, `satellite_area_unsupported`, `paired_reference_unavailable`,
  `satellite_access_unavailable`) across retries and rescans until inputs resolve or change.
- `capacity_in_service` returns `DatedInService` entries (`export_limit_mw: float | None`), and `power_limit`
  reads dated AC and export limits from `Row.limits`. A `None` or `<= 0` ceiling on the current row or any
  evaluated day refuses the claim with `UNSUPPORTED_CONFIGURATION`.
- A recorded reference steers only while its compared series match the plant's current ones ([reference
  models](../IRRADIANCE.md#tracking-geometry-transfer)); a capacity or layout edit changing those models
  invalidates the scan, retires obsolete pending candidates and schedules re-verification in the edit
  transaction (preserving owed restarts). Recording a reference retires pending candidates when its series
  differs; when the checkpoint already holds that series, a first meter keeps them and a replacement meter
  restarts from its first full day. Rescans retire them; the shadow reads references as recorded.
- At every scan and recording, a pending candidate whose reference series the product no longer builds for
  its configuration is retired. A pending candidate still observed, whose configuration, meter, source or
  series the scan no longer evaluates, reads "evidence out of date" and stays reviewable.
- A restart (a rescan, a changed reference source or model, a capacity change, or an owed outage restart:
  [outage-management.md](outage-management.md)) replays from the history limit and retires the restarted
  scope's pending candidates, keeping recorded outages, reviewed candidates, recorded references and
  candidates of other configurations or meters. Rescanning an undecided plant keeps `reference_unverified`.
- Expected energy is scaled to the capacity in service, so under a partial outage the plant reads about 1
  and lasting derating raises a further loss above 15 % of that capacity once the baseline froze on days
  healthy for the recorded state; record an outage from its own first day. Near zero for a stop is scaled to
  the panels in service. Full and unknown-effect outage hours are excluded. A scan in flight does not
  publish while a restart is owed or once evaluated outages or inputs changed.
- The meter a scan and reference belong to is the first revision of its meter period
  ([epias-collection.md](epias-collection.md)): a same-meter reconnect keeps the cursor, candidates and
  reference, while a replacement meter starts at its first full local day (activation day at midnight, next
  day otherwise). While disconnected, a scan of that meter waits, and a rescan or capacity correction keeps
  it. A scan reads time once under the plant lock and does not pass a day an open collection job of the
  meter period may still fill.
- Operator steps: there is no manual reference-recording command or console button. Fix actionable blockers
  (`paired_reference_unavailable` on the plant page; `satellite_access_unavailable` in Settings) or correct
  capacity/outages; after correcting older data, `pyracast rescan_outages` scans one plant again.
- Once a reference is recorded under current models or `single_source_holdout_v1`, repair forward: an
  earlier image accepts a recorded reference by source alone and lacks the new scan fields and backfill
  usage class.
