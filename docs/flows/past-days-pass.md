# Many past days in one job

Calculating the [past days](retrospective-values.md) of one plant's request in one pass, with every
figure as if each day were calculated alone.

## Where

- `src/pyracast/method_forecasts/past_days_pass.py` — the pass: which day comes next and when it
  ends.
- `src/pyracast/method_forecasts/pass_work.py` — what is read once: readings, weather catalogue and
  runs, weather centres' history.
- `src/pyracast/shared_correction/alike_hours.py`, `pass_base.py` — hourly results taken over from
  the day before.

## How it works

1. A job begins with the day it was sent for and goes on with the due days of its request, newest
   first, without waiting for a message, for up to `LAST_START`.
2. Each day is claimed, checked again and committed by itself. The next one is reserved before the
   commit, so that the place is not given away in between, and given back where the pass has to end
   during that commit.
3. The claim gives way to live forecasts and the morning rest before every day. Every
   `LOOK_FOR_OTHER_WORK` the pass also ends for a file, a forecast update or a customer who comes
   first. A [kept past](kept-past.md) waits for its end.
4. All days of a request know what was known when it was made, so an older day reads a part of what
   the newest one read. An hourly result is kept with the arrays it rests on: it is taken over up
   to the first day that holds another bit, and computed again from there on.
5. The results stay in the worker for the request's next job, which reads the records anew.

## Must hold

- **No figure, input or digest changes.** A new input of an hourly calculation belongs in its
  `Read`. Readings that cannot simply be cut shorter are read afresh (`_Meter.until`).
- **The day's own centre runs are chosen for each day:** they follow the rule of a target, and later
  days remember another run of the same date.
- **Two requests never share.** What is stored, taken back or deleted between two days is read by
  the next: `_meter_state` marks the readings, and `row_versions` the weather centres' runs by day,
  of which only the changed days are read again. A run can be published before the request was made
  and stored after it.
- **Memory follows the plant's record**, not the number of days: one result a name.
- **A crash loses the day in hand alone**, and a worker told to stop ends after it (`DRAINING`).

## Check

`tests/test_pass_base.py` and `tests/test_pass_work.py` compare a pass with days calculated alone.
