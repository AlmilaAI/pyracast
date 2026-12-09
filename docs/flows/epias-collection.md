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

## Production plans
- A plan link is the plant, its EIC and its units' EICs, without the market's own numbers, which it renumbers;
  a reconnect keeps the link only while that identity holds. A manual mapping wins on its dates.
- A saved hour sums the verified units' solar plan; a partial or non-solar reply is refused, an empty one
  ignored.
