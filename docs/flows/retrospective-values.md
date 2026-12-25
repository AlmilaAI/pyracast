# Past-day forecast estimates

A new plant's days before its first live day-ahead forecast are estimated without a request; Comparison
fills from the newest day back as each is calculated. A platform administrator can also request them.
Estimates start at least two days into the named weather archive and 60 days after the plant's
[history start](forecast-issuance.md#when-a-morning-runs), including any later capacity start.
The first morning job, or actual recording of forecast details before any job, limits the end.
A plant can have one open request.

- Missing days are queued newest first, after estimates an outage or capacity edit made stale, once the
  weather point's first history is
  complete, no confirmed production file is still being saved, no market reading older than the two-day
  meter lag is owed, and 60 days with production the calculation can use lie before the day
  (`missing_work` in `src/pyracast/method_forecasts/retrospective.py`). A day with an estimate from any
  morning time is not missing; unless it is stale, the console leaves it off both ends of its proposal.
  Days that older production qualifies later follow by themselves. Missing days of internal workspaces,
  and of plants whose newest details rest on withdrawn weather, are left to the administrator.
- An estimate is out of date when a person's upload, edit or withdrawal changed production in the days it
  learnt from, or corrected the plant's meter point, after it was calculated
  (`src/pyracast/method_forecasts/retrospective_freshness.py`). Such days follow the missing ones, newest
  first and each at its own morning time, once enough production at the present meter point is in. The
  console offers those of the present morning time at once. Market readings, provisional ones becoming
  final included, renew nothing.
- No pass starts, whatever its reason, until the last such correction is an hour old, so several files in
  a row cost one pass. An outage or capacity edit alone starts one at once, unless production is still
  being saved or owed.
- Outside live priority, `src/pyracast/method_forecasts/retrospective_reconcile.py` queues existing
  estimates whose capacity or plant facts revision changed, even if the figures would stay the same.
  A corrected site counts even within one weather cell. A weather withdrawal or its automatic
  altitude reassessment alone queues nothing. From the withdrawal record, a platform administrator
  can start replacement of listed estimates using current details and surviving weather.
  Until then, a capacity or outage edit keeps each estimate's historical altitude and uses
  surviving weather. An ordinary manual request adopts a reassessed altitude only for the
  days it calculates.
  An outage edit matters only if it changes the active revisions overlapping the estimate's training
  history or target day. A live day-ahead issue protects its whole target day. Other live issues
  protect their own slots. Live `MethodIssue` rows never mutate; later record edits update live days via
  append-only `MethodIssueVersion` rows ([forecast-issuance.md](forecast-issuance.md)).
- Each calculation takes the present meter point for the whole past. It uses records stored by the
  request time and weather published by the original slot on the previous day, and only
  [the version of tomorrow](../FORECAST_METHOD.md#versions). It never calls a provider.
  Units share the [background slot](background-processing.md) and yield to live work without spending an
  attempt.
- The old estimate remains visible until its replacement commits in one transaction. A change during
  calculation can invalidate the replacement and trigger fresh planning. A location change during
  calculation of a missing day makes that unit due again.
- The console identifies automatic requests and counts replacements separately. If an email delivery
  protects the estimate or calculation fails, the old result stays and the console gives the reason.
  After a final refusal, automatic work waits for the relevant records to change. A platform
  administrator can explicitly retry an eligible day.
- Customers see one committed estimate per day: the present morning time's, else the newest calculated, never
  the one closest to production. Estimates never trigger email.
