# Past-day forecast estimates

Estimating past days without a live forecast (and renewing estimates of older versions) from
stored weather and production records without calling external providers.

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility, staleness detection and reconciliation.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap, contended-finish deferral
  ([background-processing.md](background-processing.md)) and throttling.
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — which live issue keeps or holds a day, and morning rest window.

## How it works

1. **Issued live:** no calculation deletes, detaches or replaces a live issue, whatever its
   version, slot or status, reserves included: it cannot be made again (later record edits append
   `MethodIssueVersion`, [forecast-issuance.md](forecast-issuance.md)). A day needs no estimate
   only where readers show its live issue from the morning before or, else, one that stood at the
   plan deadline (`days_shown_live`), or its forecasts were [deleted](deleted-days.md); an
   estimate beside a live issue is renewed like any other. A slot
   stores one row a day, so a live issue that cannot be shown at the estimate's own slot
   (`day_ahead_slot`) leaves a day without an estimate empty, with its reason.
2. **Missing and stale work:** automatic planning queues missing days newest-first after
   stale-edit renewals once [weather history](weather-centres.md) completes, no production file
   is saving, no market reading older than the meter lag is owed (`covered_by_settlement`
   exempts settled months), and sufficient usable production history precedes the day
   (`missing_work`). A plant holds at most one open request.
3. **Staleness triggers (`retrospective_freshness.py`, `retrospective_reconcile.py`):** production
   edits/uploads/withdrawals or meter-point changes mark dependent estimates stale
   (debounced); outage or capacity edits affecting
   training history or the target day start immediately. Market readings (including settlement
   finalization) and weather withdrawals alone never queue automatic renewal. With
   `PYRACAST_FITS_PAST=renew`, estimates whose fit is not their day's renew too.
4. **Atomic swap (`retrospective_swap.py`):** each calculation uses the present meter point,
   records stored by request time, weather published by the original D−1 slot and
   [tomorrow's version](../FORECAST_METHOD.md#versions) — never calling providers. Per day, one
   transaction removes the calculations of older versions (`MethodIssueQuerySet.replaceable`) and
   stores the new estimate. Emails, [filed plans](forecast-and-comparison.md) and updates name
   live issues only; an old email that names a removed estimate lets it go
   (`forget_forecasts`). If anything else names it, the day is given up after its tries. If a
   live issue took a unit's slot since, the day is planned again; no day ends as saved or
   refused with rows of older versions left (`only_to_clear`).

## Must hold

- **No work during morning rest:** no unit starts during `past_days_rest` (`update_clock.py`);
  running units may finish. One job takes [many days](past-days-pass.md); each yields to live
  work without spending an attempt.
- **Version and scope boundaries:** estimates of versions
  [turned back from](../FORECAST_METHOD.md#versions), internal workspaces and plants resting on
  withdrawn weather wait for platform administrators.
- **Failure and concurrency safety:** if renewing a present-version estimate fails, the old
  result stays; after a final refusal, automatic work waits for records to change (admins may
  retry). Mid-run record changes invalidate replacement and replan.
- **Customer visibility:** a past day with any live round is judged by
  [that round's clock](forecast-and-comparison.md), otherwise by its committed estimate
  (present morning slot, else newest calculated). Estimates never trigger email.
