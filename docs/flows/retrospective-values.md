# Past-day forecast estimates

Past days up to yesterday that hold no forecast are estimated without a request; Comparison
fills from the newest day back as each is calculated. A platform administrator can also request them.
A day holds its forecast when the live issue made the morning before, ahead of first light, is of the
present version and no reserve (`src/pyracast/plants/present_version.py`); nothing replaces that one.
Estimates start at least two days into the named weather archive and 60 days after the plant's
[history start](forecast-issuance.md#when-a-morning-runs), including any later capacity start; a day that shows
a forecast is renewed from the ninth day on.
A plant can have one open request.

- Days whose forecast is of another version become the present one's. From the plant's first held day on
  this happens alone, and a reserve goes as soon as its day is over. Earlier days, and those of a version
  that was [turned back from](../FORECAST_METHOD.md#versions), wait for a platform administrator,
  or for a record edit that makes their estimate out of date. In one transaction per day the emails' links
  to the old forecasts are cleared, their updates and every row of other versions deleted and the new
  estimate stored (`src/pyracast/method_forecasts/retrospective_swap.py`). Sent emails keep their status,
  time and recipients. A day without enough data keeps only the reason; after a technical fault everything
  stays and the day is offered again. Deleted plants keep their rows.
- No unit starts between 08:30 and 10:00 plant time (`past_days_rest` in `src/pyracast/update_clock.py`);
  a running one may end.
- Missing days are queued newest first, after estimates an outage or capacity edit made stale, once the
  point's [weather history](weather-centres.md) is complete, no confirmed production file is still being
  saved, no market reading older than the two-day meter lag is owed (a real-time day of a completely
  settled month is not: `covered_by_settlement`), and 60 days with production the calculation can use lie before the day
  (`missing_work` in `src/pyracast/method_forecasts/retrospective.py`). A day with an estimate of the
  present version from any morning time is not missing; unless it is stale, the console leaves it off
  both ends of its proposal.
  Days that older production qualifies later follow by themselves. Missing days of internal workspaces,
  and of plants whose newest details rest on withdrawn weather, are left to the administrator.
- An estimate is out of date when a person's upload, edit or withdrawal changed production in the days it
  learnt from, or corrected the plant's meter point, after it was calculated
  (`src/pyracast/method_forecasts/retrospective_freshness.py`). Such days follow the missing ones, newest
  first and each at its own morning time, once enough production at the present meter point is in. The
  console offers those of the present morning time at once. Market readings, provisional ones becoming
  final included, renew nothing.
- No pass starts until the last such correction is an hour old, so several files in
  a row cost one pass. An outage or capacity edit alone starts one at once, unless production is still
  being saved or owed.
- Outside live priority, `src/pyracast/method_forecasts/retrospective_reconcile.py` queues existing
  estimates whose capacity or plant facts revision changed.
  A corrected site counts even within one weather cell. A weather withdrawal or its automatic
  altitude reassessment alone queues nothing. From the withdrawal record, a platform administrator
  can start replacement of listed estimates using current details and surviving weather.
  Until then, a capacity or outage edit keeps each estimate's historical altitude and uses
  surviving weather. An ordinary manual request adopts a reassessed altitude only for the
  days it calculates.
  An outage edit matters only if it changes the active revisions overlapping the estimate's training
  history or target day. A held day keeps its live `MethodIssue`; later record edits update it via
  append-only `MethodIssueVersion` rows ([forecast-issuance.md](forecast-issuance.md)).
- Each calculation takes the present meter point for the whole past. It uses records stored by the
  request time and weather published by the original slot on the previous day, and only
  [the version of tomorrow](../FORECAST_METHOD.md#versions). It never calls a provider.
  Units share the [background slot](background-processing.md) and yield to live work without spending an
  attempt.
- A change during calculation can
  invalidate the replacement and trigger fresh planning; a changed location makes a missing day due again.
- If renewing an estimate of the present version fails, the old result stays and the console gives the
  reason. After a final refusal, automatic work waits for the records to change; a platform
  administrator can retry the day.
- Customers see one forecast per past day: the live one that holds it, else the committed estimate (the
  present morning time's, else the newest calculated, never the one closest to production), else an
  older live one. Estimates never trigger email.
