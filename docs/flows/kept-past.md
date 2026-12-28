# The kept past of a forecast

Most of a forecast's work is the plant's past, which rarely changes during the day. Each full calculation
and a background preparation keep it (`src/pyracast/method_forecasts/kept_past.py`); an issue then adds only
the weather, the power in service and the age of the readings.

- `PYRACAST_KEPT_PAST` in the runtime secret: `shadow` (the default) compares and always issues the full
  calculation, `on` issues from a kept past, `off` neither keeps nor reads one.
- A kept past counts only while one question over every row it is made from (`past_inputs.py`), the rows the
  issue chose and the code of the release give the same answer; with `on` it is asked again inside the
  transaction that publishes. A column the calculation reads anew belongs in that question:
  `tests/test_past_inputs.py` fails without it. A filter in the question must not be narrower than the
  calculation's own.
- Missing, damaged, locked or different: the full calculation runs, without an error or a spent attempt.
- Each release prepares every plant anew, one plant judged first. Five plants a day are compared to the
  bit. One difference stops reuse for all plants and stands as `past_difference` until the row of that name
  in `accounts_servicecursor` is deleted; the log names the first field that differs.
- Preparation starts once a plant's yesterday is complete, looks at all plants at 05:00 and 08:00, and gives
  way to live forecasts, outage updates, the morning and the closing of the bids. It comes before the past
  days to calculate again; between the two looks a plant has its turn once an hour, however often it changes.
- The table is unlogged and left out of archives: it may be emptied at any time.

What a morning gave, on the [server](../DEPLOYMENT.md), before the next release replaces the containers:

```sh
compose logs --no-color dispatcher background worker |
  compose exec -T worker python -m pyracast.method_forecasts.past_morning 2026-12-24
```
