# The kept past of a forecast

Most of a forecast's work is the plant's past, which rarely changes during the day. Each full calculation
and a background preparation keep it (`src/pyracast/method_forecasts/kept_past.py`); an issue then adds only
the weather, the power in service and the age of the readings.

- Every live issue and every corrected version 7 outage update (`forecast_update_runtime.py`) uses a kept
  past once one plant of the release has been judged equal; until then, or when any day in a group cannot be
  served, the group is prepared in full and keeps what it made. When every day in a group is served from
  kept pasts, weather history arrays are not loaded.
- At selection, outages and capacity are judged by their effect on the learnt period; every other past input
  and the release build must match. Inside the transaction that publishes — before the first issue or
  updated version is written — the full question over every row (`past_inputs.py`), including outages,
  capacity and newer readings, is asked again; a failure rolls back and recalculates in full once without
  spending an attempt. A column the calculation reads anew belongs in that question:
  `tests/test_past_inputs.py` fails without it. A filter in the question must not be narrower than the
  calculation's own.
- Missing, damaged, locked or different: the full calculation runs, without an error or a spent attempt.
- Each release prepares every plant anew, one plant judged first. Five plants a day are compared to the
  bit. While a judgement is open, reuse waits (`past_judging`) and only its owner compares: if cut off or
  blocked on a lock, an active issuable owner retries promptly and settles its own judgement, while another
  plant may take over and settle `past_judging` only after the lease if the named owner is no longer an
  issuable plant; a judgement still open after an hour raises the `past_difference` alarm.
  One difference — or a row named `past_difference` written to `accounts_servicecursor` — stops reuse for
  all plants at once, without a release, until that row is deleted; the log names the first field that
  differs.
- Preparation starts once a plant's yesterday is complete, looks at all plants at 05:00 and 08:00, and gives
  way to live forecasts, outage updates, the morning and the closing of the bids. It comes before the past
  days to calculate again; between the two looks a plant has its turn once an hour from when its last turn
  finished, however often it changes.
- The table is unlogged and left out of archives: it may be emptied at any time.

What a morning gave, in the database (kept, full by reason, and seconds of both):

```sql
SELECT coalesce(diagnostics->>'past', 'unrecorded') AS past,
       count(*) AS issues,
       round(sum((diagnostics->>'compute_seconds')::numeric), 2) AS seconds
FROM plants_methodissue
WHERE origin = 'live' AND reference_at = '2026-12-24 05:40+00' AND status = 'issued'
GROUP BY 1
ORDER BY 2 DESC, 1;
```
