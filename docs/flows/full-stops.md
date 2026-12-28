# Full stops

Asks a person about hours in which the whole plant stood in daylight and nobody recorded it. Code:
`src/pyracast/outage_engine/stops.py`, `src/pyracast/method_forecasts/stop_judgement_runtime.py`,
`src/pyracast/incidents/stop_decisions.py`. No other rule looks for stops.

- A stop is proven by the meter and by satellites, never by forecast weather: mean power not above the
  producing limit (`produced` in `src/pyracast/plants/standing.py`) while every satellite product present sees
  the light the rule asks for. It then reaches over dimmer hours beside it, and over a night when the next
  morning stands too. A missing reading proves nothing and ends the stop within its day.
- New, imported, corrected or withdrawn readings mark the plant in the transaction that stores them, with the first
  moment they change; so does a corrected location, and a changed capacity, battery or second source behind
  the meter once stops were decided. The `judge_stops` job judges whole past days from there and clears the mark; today waits for its
  end. Until then the questions about later hours are neither shown nor mailed. A refused weather request is
  repeated later, with every day missed meanwhile. Morning forecasts go first.
- A new configuration of a plant starts without the market's readings. The judgement waits until the days that
  an earlier one held are copied to it, but not for a day the feed tried in vain or, while it is paused, never
  queued. A stop whose hours no reading covers, as while the market is disconnected, stays as it was decided;
  connecting the same meter again has all stops judged again.
- The light of a weather point is one row for each UTC day, shared by its plants and kept 150 days, with its
  request; a value that is impossible or silent is null. Days are fetched once, and again only while a
  satellite may still deliver one of the last three. The service refuses a request that names an hour after
  the present UTC day, so only passed hours are asked for and the rest is null. Older stops cannot be judged.
- Every stop gets one `StopDecision` with its reason and the rule's version, listed in the console. A stop
  is not asked about when a record, even cancelled, or a plan not cancelled covers it, a person refused it,
  a battery or second source feeds the meter, or the price explains it: zero or less for most of its proven
  hours, at a plant recorded as paid the market price on each day it stood (`paid_market_price`). A plant at a
  fixed price, unlicensed or with its scheme not recorded has no known reason to stand, so it is asked.
- Ask only while the last standing interval ended less than seven elapsed days ago, matching the
  [nightly refresh](epias-collection.md). An import, correction or new judgement starts no new clock.
  A long stop stays current with fresh evidence. Silence proves neither continuation nor return.
  Older stops keep their proof without a new question, regardless of size.
- The dispatcher retires pending questions at expiry, even without new readings. Reads and reviews
  enforce the same cutoff while a plant is busy. A recovered stop at a plant nobody outside Pyracast
  sees can reopen on visibility only within that period. Retirement leaves the judgement and the
  readings used by forecasts and scores intact.
- Forecast links to the latest pending stop and Comparison to one overlapping the displayed hours.
  The card in [Outages](outage-management.md) records nothing. Later readings can move or withdraw
  it until answered. An answered question stays as asked and later hours can raise another one.
- The answer `The plant was running` (stored as a refusal) means that the readings are missing or wrong. It
  holds for the whole run of zeros, over dim and silent days, until production returns: nobody is asked
  about the run again, [the forecast](../FORECAST_METHOD.md) learns from none of its zeros and no error
  figure counts them (`src/pyracast/plants/false_zeros.py`). Meanwhile
  the plant is among the [steps waiting for us](delivery-health-check.md). A recorded outage outweighs it.
- The card offers undo for seven plant days from the answer, even if the stop has since expired.
  Undo never reopens an expired question. Both actions request recomputation of forecasts and past
  days, as recording an outage does.
- The hours of every other proven stop are left out of what the forecast learns from once the plant
  produces again, whatever its reason, unless a battery or second source feeds the meter.
- The one regular daily email asks about a plant that stood until yesterday's dusk; an update never does.
