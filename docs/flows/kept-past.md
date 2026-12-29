# The kept past of a forecast

Most of a forecast's work is the plant's past, which rarely changes during the day. Full calculations and
background preparation can populate the kept-past store (`src/pyracast/method_forecasts/kept_past.py`); an
issue then adds only the weather, the power in service and the age of the readings.

- Eligible live issues and corrected version 7 outage updates (`forecast_update_runtime.py`) use a kept
  past once one plant of the build has been judged equal. An outage update group is eligible only when all
  changed days and the recorded calculation are known corrected version 7 and at least one changed target is
  today or later in Istanbul: a past-only group runs in full, whereas a mixed group can enter reuse. Meter
  selection still runs in full. Until approval, or when any asked day in a group cannot be served, weather
  history is loaded for the group and unserved days are calculated in full; when every asked day in a group
  is served from kept pasts, weather history arrays are not loaded. A full calculation does not have to save
  a past: an update pinned to an older fit leaves the current fit's stored past intact, and a skipped or
  locked write lets issuance succeed without storing a past.
- At selection, outages and capacity are judged by their effect on the learnt period; every other past input
  and the calculation build must match. Inside the transaction that publishes — before the first issue or
  updated version is written — the full question over every row (`past_inputs.py`), including outages,
  capacity and newer readings, is asked again; a failure rolls back and recalculates in full once without
  spending an attempt. A column the calculation reads anew belongs in that question:
  `tests/test_past_inputs.py` fails without it. A filter in the question must not be narrower than the
  calculation's own.
- Missing, damaged, locked or different: the full calculation runs, without an error or a spent attempt.
- Each calculation build prepares every plant anew, one plant judged first. Five plants a day are compared
  to the bit. Three separate blocks gate reuse:
  - A pending comparison blocks only its plant until that comparison clears its record by matching.
  - A recorded difference—including one recorded when an interrupted comparison is recovered—discards that
    plant's stored calculations and blocks that plant until the next Istanbul midnight after recording or a
    new calculation build; only newly computed pasts can serve after reuse resumes. For an actual mismatch,
    check the server log for the plant and the first differing field; recovery of an interrupted comparison
    records the block without comparing fields.
  - A fleet stop (`past_difference` lane row in `accounts_servicecursor`) blocks every plant until the row
    is deleted.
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
