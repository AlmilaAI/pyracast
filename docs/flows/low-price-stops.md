# Stops at low prices

Market-paid Turkish plants stand when the price is near zero ([MARKET.md](../MARKET.md)). The
system enters tomorrow's stop as a planned outage once the final prices are out.

## Where

- `src/pyracast/method_forecasts/price_stop_rule.py`, `price_stop_inputs.py`,
  `price_stop_limits.py`, `price_stops.py` — the limit; `price_stop_calls` gives limit and hours of
  any day from the records of a moment, reading meters through two days before.
- `src/pyracast/method_forecasts/price_stop_runtime.py` — `enter_price_stops`, a step of the
  dispatcher.
- `src/pyracast/incidents/price_calls.py`, `operations.py` — `PriceCall`,
  `settle_price_calls`, `hide_price_calls`, `set_price_stops`.
- `web/src/features/plant/outage/price-stops.tsx` — the folded group and the switch.

## How it works

1. From complete final prices for tomorrow until midnight, each eligible plant is decided: hours
   at or below its limit with the sun above ten degrees.
   - **Learned:** from hours that stood, at most 2 % of `rated_power_mw`, on two dates since
     the market pays.
   - **Starting:** else `STARTING_LIMIT`, from the first market day and without readings. A last
     day at such prices on which the plant ran ends it until it stands again. Days before
     `STARTS_ON` have none and keep their stops and forecasts.
2. The oldest try comes first; if the facts moved meanwhile, the next cycle decides anew. Stops
   whose pay or switch ended go at once. `settle_price_calls` keeps one planned `price` record for
   each run of hours.
3. The records reach figures, mails, workbooks and scores like a person's planned stop. No round
   is recalculated for them: the zeros are laid over at read time, so the plan-hour figure holds
   only records made before the plan deadline.
4. The Forecast shows `price_awaited` where the market pays tomorrow, until its prices are stored.
5. **Past days** (`price_stop_past.py`; `PYRACAST_PRICE_STOP_PAST` empty, `measured` or `all`):
   each night, and before a plant's first forecast, days without a live round get the stops the
   rule would have told (planned, `stated_at` the afternoon before) unless their prices came after
   the plan deadline. Hours that stood untold get ended records for the learning alone
   (`ONLY_SEEN`), which no firm sees. Such days are estimated again.

## Must hold

- **Who:** the plant's own pay record must say market pay that day; the public support register
  can only speak against it. Unknown and fixed pay are never called.
- **A person wins:** any change by a person makes the record the firm's own
  (`automatic=False`); hours a person planned, changed or removed are left alone. A person's plan
  takes its hours from the system's record.
- **Origin:** `created_by` is null and `IncidentRevision.snapshot["price_call"]` holds rule
  version, limit, its `basis`, pay and prices. `IncidentEvidence.called` marks these records.
- **Wrong stops stay:** a passed day shows and scores the hours as told, also where the plant
  ran. Only the learning reads them.
- **Hidden only while called:** the learning skips the hours in which the plant stood only where a
  call protects the day. It reads them with the switch off or the pay unknown
  (`read_by_learning`), from `price_call.until` on, when fixed pay begins, and for days without a
  limit (`learns_price_stops` in the issue's inputs).
- **No questions:** they need no receipt, ask nothing and explain a proven stop around
  them unless one of its hours cost more than 500 TL/MWh.
