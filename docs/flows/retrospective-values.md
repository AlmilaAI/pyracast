# Past-day forecast estimates

Estimating unforecast past days (or renewing older versions) from stored weather and production
records without calling external providers.

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility, staleness detection and reconciliation.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap, contended-finish deferral
  ([background-processing.md](background-processing.md)) and throttling.
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — holding-forecast definition and morning rest window.

## How it works

1. **Holding forecast:** a day holds its forecast when a pre-daylight morning live issue of the
   present non-reserve version exists (`present_version.py`); nothing replaces it (later record
   edits append `MethodIssueVersion`, [forecast-issuance.md](forecast-issuance.md)).
2. **Missing and stale work:** automatic planning queues missing days newest-first after
   stale-edit renewals once [weather history](weather-centres.md) completes, no production file
   is saving, no market reading older than the meter lag is owed (`covered_by_settlement`
   exempts settled months), and sufficient usable production history precedes the day
   (`missing_work`). A plant holds at most one open request.
3. **Staleness triggers (`retrospective_freshness.py`, `retrospective_reconcile.py`):** human
   production edits/uploads/withdrawals or meter-point changes mark dependent estimates stale
   (debounced so consecutive uploads cost one pass); outage or capacity edits affecting
   training history or the target day start immediately. Market readings (including settlement
   finalization) and weather withdrawals alone never queue automatic renewal.
4. **Atomic swap (`retrospective_swap.py`):** each calculation uses the present meter point,
   records stored by request time, weather published by the original D−1 slot and
   [tomorrow's version](../FORECAST_METHOD.md#versions) — never calling providers. Per day, one
   transaction clears old email links (keeping sent status, time and recipients), detaches
   [filed plans](forecast-and-comparison.md) from the outgoing issues and versions, removes
   older versions and stores the new estimate. Filed hours, figure stamps, incident revision
   IDs and trial flags survive renewal.

## Must hold

- **No work during morning rest:** no unit starts during `past_days_rest` (`update_clock.py`);
  running units may finish. Units share the [background slot](background-processing.md) and
  yield to live work without spending an attempt.
- **Version and scope boundaries:** reserves replace once their day ends; versions
  [turned back from](../FORECAST_METHOD.md#versions), internal workspaces and plants resting on
  withdrawn weather wait for platform administrators.
- **Failure and concurrency safety:** if renewing a present-version estimate fails, the old
  result stays; after a final refusal, automatic work waits for records to change (admins may
  retry). Mid-run record changes invalidate replacement and replan.
- **Customer visibility:** each past day shows one forecast: holding live issue, else committed
  estimate (present morning slot, else newest calculated — never closest to production), else
  older live issue. Estimates never trigger email.
