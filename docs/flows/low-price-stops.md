# Stops at low prices

Below its grid fee a market-paid plant earns more standing ([PLANTS.md](../PLANTS.md)). The system
enters tomorrow's stop as a planned outage once the final prices are out.

## Where

- `src/pyracast/method_forecasts/price_stop_rule.py`, `price_stop_inputs.py`,
  `price_stop_limits.py`, `price_stops.py` — the limit; `price_stop_calls` gives it and the hours of
  any day, reading meters through two days before.
- `src/pyracast/market_rules/grid_fees.py` — the fees [of the console](publishing.md#market-rates).
- `src/pyracast/method_forecasts/price_stop_runtime.py` — `enter_price_stops`, run by the
  dispatcher.
- `src/pyracast/incidents/price_calls.py`, `operations.py` — `PriceCall`,
  `settle_price_calls`, `hide_price_calls`, `set_price_stops`.
- `web/src/features/plant/outage/price-stops.tsx`, `price_stop_costs.py` — the folded group.

## How it works

1. From complete final prices until midnight, each eligible plant is decided for tomorrow: hours
   up to its limit with the sun above ten degrees.
   - **Grid fee:** prices below the fee of its grid level (unknown: the lower) from the first
     market day, even if it runs. Days before `STARTS_ON` with a live round have none.
   - **Learned:** a higher limit, at most `highest_limit`, from hours that stood (2 % of
     `rated_power_mw`) on two market-paid dates. Running there ends it.
   - **Starting:** `STARTING_LIMIT` where no fee is known, until the plant runs.
2. If the facts moved meanwhile, the next cycle decides anew. Stops whose pay or switch ended go
   at once. `settle_price_calls` keeps one planned `price` record for each run of hours.
3. The records reach figures, mails, workbooks and scores like a person's planned stop. No round
   is recalculated: the zeros are laid over at read time, in the plan-hour figure only those
   known by its deadline.
4. The Forecast shows `price_awaited` until tomorrow's prices are stored.
5. **Past days** (`price_stop_past.py`; `PYRACAST_PRICE_STOP_PAST` empty, `measured` or `all`):
   each night, and before a plant's first forecast, days without a live round get the stops the
   rule would have told (planned, `stated_at` the afternoon before) unless their prices came after
   the plan deadline. Hours that stood untold get records for the learning alone (`ONLY_SEEN`).
   Their estimates are renewed.
6. The group names the fee and last year's loss from running, MWh × (fee − price) by today's
   register, and doubts the pay after ten days run through.

## Must hold

- **Fees known then:** a day keeps those on record when it began; later entries move only days
  to come. Before `STARTS_ON` past days take the one in force.
- **Who:** the plant's own pay record must say market pay that day; the public support register
  can only speak against it.
- **A person wins:** any change by a person makes the record the firm's own
  (`automatic=False`); hours a person planned, changed or removed are left alone.
- **Origin:** `created_by` is null, `IncidentEvidence.called` true and
  `IncidentRevision.snapshot["price_call"]` holds rule version, limit, `basis`, pay and prices.
- **Wrong stops stay:** a passed day shows and scores the hours as told.
- **Hidden only while called:** the learning skips standing hours only where a call protects the
  day. It reads them with the switch off or the pay unknown (`read_by_learning`), from
  `price_call.until` on (fixed pay) and for days without a limit (`learns_price_stops`).
- **No questions:** they need no receipt, ask nothing and explain a proven stop around them unless
  one of its hours cost more than 500 TL/MWh.
