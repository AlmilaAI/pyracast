# Past-day forecast estimates

Estimating past days without a live forecast (and renewing estimates of older versions) from
stored weather and production records without calling external providers.

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility, staleness detection and reconciliation.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap, contended-finish deferral
  ([background-processing.md](background-processing.md)) and throttling.
- `src/pyracast/method_forecasts/past_days_pass.py`, `pass_work.py`,
  `src/pyracast/shared_correction/pass_base.py`, `alike_hours.py` — one job over many days of a
  request, and what those days share.
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — which live issue keeps or holds a day, and morning rest window.

## How it works

1. **Issued live:** no calculation deletes, detaches or replaces a live issue, whatever its
   version, slot or status, reserves included: it cannot be made again (later record edits append
   `MethodIssueVersion`, [forecast-issuance.md](forecast-issuance.md)). A day needs no estimate
   only where readers show its live issue (`days_shown_live`); an estimate shown beside a live
   issue is renewed like any other. A slot stores one row a day, so a live issue that cannot be
   shown at the estimate's own slot (`day_ahead_slot`) leaves a day without an estimate empty,
   with its reason.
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
   transaction removes the calculations of older versions (`MethodIssueQuerySet.replaceable`) and
   stores the new estimate. Emails, [filed plans](forecast-and-comparison.md) and updates name
   live issues only; an old email that names a removed estimate lets it go
   (`forget_forecasts`). If anything else names it, the day is given up after its tries. If a
   live issue took a unit's slot since, the day is planned again; no day ends as saved or
   refused with rows of older versions left (`only_to_clear`).
5. **One pass a request (`past_days_pass.py`):** a job goes on from day to day, newest first,
   for up to `LAST_START`. Every day is claimed, checked and committed by itself, so a stop loses
   the day in hand alone. Before each day the claim gives way to live work; now and then the pass
   also looks for a file, a forecast update or a customer who comes first. What it computed stays
   in the worker for the request's next job.
6. **What the days share (`pass_work.py`, `alike_hours.py`):** all days of a request know what was
   known when it was made, so readings, weather and centre runs of the history are read once. An
   hourly result is taken over only as far as the arrays it rests on hold the same bits as last
   time; the days from the first other bit on are computed again. The day's own centre runs follow
   the rule of a target and are chosen for each day.

## Must hold

- **A pass changes no figure:** a day stores the figures, inputs and digests that it would store
  alone. New inputs of an hourly calculation belong in its `Read`; a case that cutting the newest
  day's readings does not cover is read afresh (`_Meter.until`).
- **Two requests never share**, and a pass holds one record of the plant, however many days it
  computes.
- **No work during morning rest:** no unit starts during `past_days_rest` (`update_clock.py`);
  running units may finish. Units share the [background slot](background-processing.md) and
  yield to live work without spending an attempt.
- **Version and scope boundaries:** estimates of versions
  [turned back from](../FORECAST_METHOD.md#versions), internal workspaces and plants resting on
  withdrawn weather wait for platform administrators.
- **Failure and concurrency safety:** if renewing a present-version estimate fails, the old
  result stays; after a final refusal, automatic work waits for records to change (admins may
  retry). Mid-run record changes invalidate replacement and replan.
- **Customer visibility:** each past day shows one forecast: holding live issue, else committed
  estimate (present morning slot, else newest calculated — never closest to production), else
  older live issue. Estimates never trigger email.
