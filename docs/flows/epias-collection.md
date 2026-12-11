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
- The nightly window ends at 09:00 region-local. Jobs retry every half hour, and a lost claim is retaken
  half an hour later; any retry reaching 09:00 moves forward to 08:55, or to the end of a provider pause
  or lost lease if later, for one final attempt (none if the lease ends within a cycle of 09:00). Dispatch
  publishes one market job per cycle (about ten in the final five minutes, in due order). Open jobs fail
  at 09:00; in-flight requests still store.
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
- A manual link is checked against the dated plant catalogue at save and on each read: missing evidence
  allows it, an ambiguous or failed check refuses it, and a contradiction refuses the save or marks the
  link contradicted so covered days keep failing, supply no official plan hours, and keep masking
  shadowed automatic links until revoked.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
- A changed market response (including a wrong-typed plant-list EIC) stores nothing; the job records it,
  keeps its automatic returns and stays counted in `market_response_changed` — even while a retry, backfill
  or recheck runs — until that day stores, another link takes over, or a day passes.

## Checks
- `check_market_responses` and `check_settlement_corrections` are read-only host commands for platform
  administrators. They read through the collection path under the console permit, one logical call per
  permit, wait while collection work is due, and print counts and fixed outcomes only.
- `check_market_responses` compares the given realtime day, plan day and settlement month against what
  the current meter period and plan link stored (newest copy, or newest before `--stored-before DAY`, so
  a change the nightly re-read already stored is still seen). `check_settlement_corrections` bounds
  changes in stored settlement hours between reads and re-reads the three months nightly collection no
  longer revisits; a month without stored hours is not re-read and leaves the run incomplete.
