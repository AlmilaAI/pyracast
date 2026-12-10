# EPİAŞ meter and plan data

Meter readings and first-version production plans (KGÜP) from EPİAŞ; `src/pyracast/metering/` owns them, and
[production-values.md](production-values.md) says which reading counts.

## Connecting a plant
- A plant connects by itself only with one real-time match, at most one settlement match, no other plant
  claiming its EIC and no last connection of that EIC in another workspace; otherwise a platform administrator
  decides.
- A manual disconnect holds the feed until a verified Reconnect or another declared EIC. Clearing or changing
  the EIC disables the old feed before the new configuration queues work.

## The shared market account
- One credential pair serves every workspace, and one account row admits every EPİAŞ request, one at a time. A
  429 pauses all of it for its Retry-After, never less than one dispatcher cycle; bad or missing credentials
  pause it too.
- Work due that morning (plans, yesterday's readings) goes first (`src/pyracast/metering/market_priority.py`).

## Meter readings
- Market days and hour labels are Istanbul time ([IRRADIANCE.md](../IRRADIANCE.md)), while the nightly window
  is region-local. Settlement injection arrives the next month: an empty answer is unpublished, never zero.
- The nightly window ends at 09:00 region-local. Its jobs retry every half hour, and a claim whose worker died
  is taken again half an hour later. A time that would reach 09:00 is brought forward to one lease before it
  (08:55), or to the end of a provider pause or of the lost claim's lease when later, so the job gets one more
  attempt; a lease that ends within a dispatcher cycle of 09:00 can leave none. The dispatcher publishes one
  market job per cycle, so about ten jobs can start in the last five minutes before 09:00, in the order they
  fall due. A job still open at 09:00 fails; an answer whose request started before then is still stored.
- A job pins connection revision, provider identity and configuration; any change supersedes it before it
  writes.
- A meter period is the unbroken run of a connection's revisions that measure one meter
  (`src/pyracast/metering/meter_periods.py`): collection, repair, outage scope and settlement evidence carry
  across a same-meter reconnect, while each activation keeps its own fence. A revision gap, another EIC or
  realtime ID, a replaced settlement ID or the EIC recorded by another connection in between starts a new
  period. Only the writer checks the settlement ID; the database refuses the other breaks and keeps the
  revisions of one EIC in append order.
- A reconnect's initial batch skips each day and month an earlier activation of the meter period collected
  whole under the current IDs and EIC, so a same-meter reconnect queues only what the meter missed.
- A decoded answer the reader cannot use is a changed market response: an energy key missing from every row,
  a broken type, interval or page rule, or an hour above ten times the plant's power ceiling
  (`src/pyracast/metering/plausibility.py`). Nothing of it is stored; the job records it and ends failed, and
  delivery health raises `market_response_changed` until the same period succeeds or for a day after its last
  failed attempt. Refusals, empty answers and a body that is not JSON keep their outcomes. A settlement plant
  once resolved is never looked up again, so a directory answer cannot erase it.

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed market response, judged as for meter readings on the plant's hourly total, stores nothing; the job
  records it, keeps its automatic returns and stays counted in `market_response_changed`, also while a retry,
  backfill or recheck is queued or running, until that day is stored, another link takes the day over, or a
  day has passed since its last changed answer.

## Checks
- `check_market_responses` and `check_settlement_corrections` are read-only host commands for a platform
  administrator. They read through the collection path with the console permit, one call (a plan read with
  its unit lookups, as the collection reads it) per permit, and wait while collection work is due. They print counts and fixed outcomes, never a value, identifier or name.
- `check_market_responses` compares the given realtime day, plan day and settlement month with what the
  current meter period and plan link stored, by default the newest copy, with `--stored-before DAY` the newest
  copy stored before that day, so a change the nightly re-read already stored is still seen.
  `check_settlement_corrections` bounds every change of a stored settlement hour between two reads and re-reads
  the three months the nightly collection no longer revisits; a month without stored hours is not re-read and
  leaves the run incomplete.
