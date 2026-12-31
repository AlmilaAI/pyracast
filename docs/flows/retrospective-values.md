# Past-day forecast estimates

Estimating past days without a live forecast, and renewing older versions, from stored records.

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility and staleness.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap and
  [deferral](background-processing.md).
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — which live issue holds a day, and the morning rest.

## How it works

1. **Issued live:** no calculation deletes, detaches or replaces a live issue, reserves included
   (record edits append `MethodIssueVersion`, [forecast-issuance.md](forecast-issuance.md)). A day
   needs no estimate where readers show its live issue from the morning before, else one that
   stood at the plan deadline (`days_shown_live`), or its forecasts were [deleted](deleted-days.md). A live
   issue that cannot be shown but holds the estimate's slot (`day_ahead_slot`) leaves the day
   empty, with its reason.
2. **Missing and stale work:** automatic planning queues missing days newest-first after
   stale-edit renewals once [weather history](weather-centres.md) completes, no production file
   is saving, no market reading older than the meter lag is owed (`covered_by_settlement`
   exempts settled months), and enough usable production precedes the day (`missing_work`). All
   wait while earlier weather arrives (`earlier_days_arrive`). A plant holds one open request.
3. **Staleness triggers:** production edits/uploads/withdrawals or meter-point changes mark
   dependent estimates stale (debounced); outage or capacity edits affecting training history or
   the target day start immediately. Market readings, settled ones too, and weather withdrawals
   alone never queue renewal. With `PYRACAST_FITS_PAST=renew`, estimates whose fit is not their day's renew too.
4. **Atomic swap:** each calculation uses the present meter point,
   records stored by request time, weather published by the original D−1 slot and
   [tomorrow's version](../FORECAST_METHOD.md#versions) — never calling providers. For a market
   closing (`Closing`, `gate.py`) only runs published before it count, for learning too, by usual
   lag where none is recorded. Per day, one transaction removes calculations of older versions
   (`MethodIssueQuerySet.replaceable`) and stores the estimate. Emails, [filed plans](forecast-and-comparison.md) and updates name
   live issues only; an old email that names a removed estimate lets it go
   (`forget_forecasts`). If anything else names it, the day is given up after its tries. A slot
   that a live issue took since is planned again; no day keeps rows of older versions
   (`only_to_clear`).
5. **First day** (`src/pyracast/plants/past_start.py`): one dated console setting, no day
   before `FIRST_DAY_WITH_WEATHER`. Moved earlier, settled meters ask for the months before it,
   then plant facts and their weather begin earlier and their estimates renew. Moved later,
   waiting days are dropped when claimed; calculated ones stay and are renewed.

## Must hold

- **Morning rest:** no unit starts during `past_days_rest`; running units may finish. One job
  takes [many days](past-days-pass.md); each yields to live work without spending an attempt.
- **Scope:** estimates of versions [turned back from](../FORECAST_METHOD.md#versions), internal
  workspaces and plants resting on withdrawn weather wait for platform administrators.
- **Failure and concurrency safety:** if renewing a present-version estimate fails, the old
  result stays; after a final refusal, automatic work waits for changed records or weather
  (admins may retry). Record changes mid-run replan the day.
- **Customer visibility:** a past day with any live round is judged by
  [that round's clock](forecast-and-comparison.md), otherwise by its committed estimate
  (present morning slot, else newest calculated). Estimates never trigger email.
