# Stops at low prices

Below its grid fee a market-paid plant earns more standing ([PLANTS.md](../PLANTS.md)). The system
enters tomorrow's stop as a planned outage once final prices are out.

## Where

- `src/pyracast/method_forecasts/price_stop_rule.py`, `price_stop_inputs.py`,
  `price_stop_limits.py`, `price_stops.py` — `price_stop_calls` gives the limit and hours of any
  day, reading meters through two days before.
- `src/pyracast/market_rules/grid_fees.py` — the fees [of the console](publishing.md#market-rates).
- `src/pyracast/method_forecasts/price_stop_runtime.py` — `enter_price_stops`, run by the
  dispatcher.
- `src/pyracast/incidents/price_calls.py`, `operations.py` — `PriceCall`,
  `settle_price_calls`, `hide_price_calls`, `set_price_stops`.
- `web/src/features/plant/outage/price-stops.tsx`, `price_stop_costs.py` — the folded group.

## How it works

1. From complete final prices until midnight, each eligible plant is decided for tomorrow: hours
   up to its limit with the sun above ten degrees.
   - **The firm's own:** the price it entered (`own_limit`) goes first at any pay, in all daylight
     hours.
   - **Grid fee:** prices below the fee of its grid level (unknown: the lower) from the first
     market day, even if it runs; live days before `STARTS_ON` have none.
   - **Learned:** a higher limit, at most `highest_limit`, from hours that stood (2 % of
     `rated_power_mw`) on two market-paid dates. Running there ends it.
   - **Starting:** `STARTING_LIMIT` where no fee is known, until the plant runs.
2. Each run of hours is one planned `price` record. Stops whose pay or switch ended go at once.
3. The records reach figures, mails, workbooks and scores like a person's planned stop. No round
   is recalculated: zeros are laid over at read time, in the plan-hour figure only those known
   by its deadline.
4. The Forecast shows `price_awaited` until tomorrow's prices arrive.
5. **Past days** (`price_stop_past.py`; `PYRACAST_PRICE_STOP_PAST` empty, `measured` or `all`):
   nightly, and before a plant's first forecast, days without a live round get the stops the
   rule would have told (planned, `stated_at`) unless their prices or the
   firm's choice came after the plan deadline. Hours that stood untold only teach (`ONLY_SEEN`).
6. Where it may call without an own limit, the group names the fee and last year's loss,
   fed-in MWh × (fee − price) as known now, and doubts the pay after ten fully read days without
   a stop.

## Must hold

- **Known then:** a day keeps the fees and the firm's choice on record when it began; choices
  (`PriceStopSetting`) are only added. Before `STARTS_ON` past days take the fee in force.
- **Who:** without an own limit the plant's pay record must say market pay that day; the public
  support register can only speak against it. Else "off" only withdraws the own limit.
- **A person wins:** hours a person planned, changed or removed are left alone; their record
  is the firm's (`automatic=False`).
- **Origin:** `created_by` is null, `IncidentEvidence.called` true and
  `IncidentRevision.snapshot["price_call"]` holds rule version, limit, `basis`, pay and prices.
- **Wrong stops stay:** a passed day shows and scores the hours as told.
- The call excludes standing hours only while it protects the day. When off or pay is unknown
  (`read_by_learning`), from `price_call.until` (fixed pay) or without a limit (`learns_price_stops`),
  those readings face the usual [learning rules](full-stops.md#repeated-midday-zeros).
- **No questions:** they need no receipt and explain a proven stop around them unless one of its
  hours cost more than 500 TL/MWh.
