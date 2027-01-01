# Live readings in settled terms

At some plants the live meter runs hours late or reads another scale than the settled one. There
the days not yet settled are learnt as the settled meter would have shown them.

## Where

- `src/pyracast/method_forecasts/settled_terms.py` — proof, mapping and the reading of each open
  day; frozen limits, no database.
- `src/pyracast/method_forecasts/learnt_readings.py` (`learning_mask`) — which readings a forecast
  learns from; `clock_evidence.py` keeps them in its record.
- `src/pyracast/method_forecasts/settled_month.py`, `settled_terms_score.py` — the monthly
  comparison and its verdict.
- `src/pyracast/plants/present_version.py` (`SETTLED_TERMS`) — the switch.

## How it works

1. **Proof:** over the last settled days, both meters are compared day by day. Only a large gap in
   hours or in scale turns the rule on. Other plants keep the
   [rule for shifted hours](../FORECAST_METHOD.md#conventions).
2. **Mapping:** a settled hour is a mix of the live hours near it, no weight below zero, learnt
   from the same days. With too few of them the plant keeps today's readings.
3. **Each open day** is taken in settled terms, by the clock alone, as read, or left out,
   whichever is nearest to the learnt days. Only a mapping that changes the scale asks the
   satellites, for the light that had arrived by the forecast's cutoff.
4. **Self-watch:** once every hour of a month is settled, its morning forecasts are calculated
   again with both readings, a day at a time, in the place of a [kept past](kept-past.md) and
   only while nothing else waits. Two months together worse than the limit turn the rule off at
   that plant; two that are not turn it on again.

## Must hold

- **A stop proves nothing:** a day whose daylight an outage or stop comes near is no evidence for
  the proof, the midpoint or the scale. An hour is left out by one clock only.
- **Growth proves nothing:** the scale is judged only against days with the capacity in force on
  the newest settled day. Growth that nobody entered can still leave days out.
- **No verdict without a comparison:** months without compared energy count neither way, and one
  month alone leaves the rule on. A finished month is not judged again after a later EPİAŞ
  correction.
- **Missing stays missing:** a live hour without a reading fills no settled hour. A person's
  entries are learnt as entered.
- **Settled days in the dark** teach nothing at any plant, also where no live reading is held.
- **A record replays itself:** the readings used stand in the forecast's inputs
  (`provisional_clock`). Neither switch nor verdict changes a stored forecast or renews one.

## Check

The console names the days read in settled terms under "Provisional hours out of step". A plant
turned off or on logs `settled_terms_switched`.
