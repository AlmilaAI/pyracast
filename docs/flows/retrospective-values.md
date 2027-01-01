# Past-day forecast estimates

## Where

- `src/pyracast/method_forecasts/retrospective.py` (`missing_work`), `retrospective_freshness.py`,
  `retrospective_reconcile.py` — eligibility and staleness.
- `src/pyracast/method_forecasts/retrospective_runtime.py`, `retrospective_swap.py`,
  `retrospective_throttle.py` — execution, atomic swap and
  [deferral](background-processing.md).
- `src/pyracast/plants/present_version.py`, `src/pyracast/update_clock.py` (`past_days_rest`)
  — live days, morning rest.

## How it works

1. Live issues and reserves stay. Skip live days (`days_shown_live`) and
   [deleted days](deleted-days.md). An unshowable live issue holding the slot leaves
   its refusal.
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
4. **Atomic swap** uses request-time records, the present meter point and
   [tomorrow's version](../FORECAST_METHOD.md#versions). No provider calls. Weather stops
   at the original morning, or with the archive strictly before sale (`Closing`, usual
   lag without recorded publication). Sale and plan share that estimate. Replace older
   versions together. Release old mail links (`forget_forecasts`), refuse other references
   and replan slots taken live.
5. **First day** (`src/pyracast/plants/past_start.py`): one dated console setting. Days before
   4 April 2026 open with `all` and wait, plant by plant, for
   [their weather](weather-extensions.md) and the archive (`_has_weather`), so that each is
   calculated once. Moved earlier, settled meters ask for the months before it, then facts,
   weather and estimates follow. Moved later, waiting days are dropped; calculated ones stay.

6. **GİP** follows renewals and [near hours](country-weather.md). The last day opened goes
   first within the request. `intraday.py` keeps the closing and adds one 06:35 Istanbul round
   under `diagnostics` only with newer evening weather. Keep its training through D−2 unless
   yesterday's readings arrived before the round and pass live checks. An empty object
   records no usable round. Deleting or replacing the closing removes both.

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
