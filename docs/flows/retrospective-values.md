# Past-day forecast estimates

Estimating past days without a live forecast, and renewing older versions.

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility and staleness.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap and
  [deferral](background-processing.md).
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — live days, morning rest.

## How it works

1. **Issued live:** no calculation deletes, detaches or replaces a live issue, reserves included
   (record edits append `MethodIssueVersion`, [forecast-issuance.md](forecast-issuance.md)). A day
   needs no estimate where readers show a live issue (`days_shown_live`), or its forecasts were
   [deleted](deleted-days.md). A live issue that cannot be shown but holds the estimate's slot
   (`day_ahead_slot`) leaves the day empty, with its reason.
2. **Missing and stale work:** automatic planning queues missing days newest-first after
   stale-edit renewals once [weather history](weather-centres.md) completes, no production file
   is saving, no market reading older than the meter lag is owed (`covered_by_settlement`), and
   enough usable production precedes (`missing_work`). All
   wait for earlier weather, a day at most from the facts that first ask for it
   (`waiting_for_earlier_weather`). A plant holds one open request.
3. **Staleness triggers:** production edits/uploads/withdrawals or meter-point changes mark
   dependent estimates stale (debounced); outage or capacity edits before the target day's end
   start immediately. Market readings and weather withdrawals never do. With
   `PYRACAST_FITS_PAST=renew`, estimates whose fit is not their day's renew too; with
   `PYRACAST_WEATHERNEXT_PAST=all`, those as of the morning once, when the plant has the
   [whole archive](country-weather.md) and its earliest learning.
4. **Atomic swap:** each calculation uses the present meter point,
   records stored by request time, weather published by the original D−1 slot and
   [tomorrow's version](../FORECAST_METHOD.md#versions) — never calling providers. With that
   archive, runs published until the sale closes count (`Closing`), by usual lag where none is
   recorded; the one estimate serves sale and plan. One transaction a day removes older versions
   (`MethodIssueQuerySet.replaceable`) and stores the estimate. Emails,
   [filed plans](forecast-and-comparison.md) and updates name live issues only; an old email that names a removed estimate lets it go
   (`forget_forecasts`); anything else that names it ends the day's tries. A slot
   a live issue took since is planned again; no day keeps older versions
   (`only_to_clear`).
5. **First day** (`src/pyracast/plants/past_start.py`): one dated console setting. Days before
   4 April 2026 open with `all` and wait, plant by plant, for
   [their weather](weather-extensions.md) and the archive (`_has_weather`), so that each is
   calculated once. Moved earlier, settled meters ask for the months before it, then facts,
   weather and estimates follow. Moved later, waiting days are dropped; calculated ones stay.

## Must hold

- **Morning rest:** no unit starts during `past_days_rest`. One job
  takes [many days](past-days-pass.md); each yields to live work without spending an attempt.
- **Scope:** estimates of versions [turned back from](../FORECAST_METHOD.md#versions), internal
  workspaces and plants resting on withdrawn weather wait for platform administrators.
- **Failure and concurrency safety:** an estimate whose renewal fails stays. A refused day is
  tried again after 1, 2, 4, 8 and 16 days, then every 30 (`refusals`); other facts or a changed
  outage before it start anew. Record changes mid-run replan the day.
- **Customer visibility:** a past day with any live round is judged by
  [that round's clock](forecast-and-comparison.md), otherwise by its estimate
  (present slot, else newest).
