# Stops at low prices

The system enters tomorrow's stop of a market-paid Turkish plant as a planned outage once the
final day-ahead prices are out, because such plants stand when the price is near zero
([MARKET.md](../MARKET.md)). Nobody is asked.

## Where

- `src/pyracast/method_forecasts/price_stop_rule.py`, `price_stop_inputs.py`,
  `price_stops.py` — the learned limit; `price_stop_calls(plant, days, as_of=...)` gives limit
  and hours of any day from the records of that moment, reading meters through two days before.
- `src/pyracast/method_forecasts/price_stop_runtime.py` — `enter_price_stops`, a step of the
  dispatcher.
- `src/pyracast/incidents/price_calls.py`, `operations.py` — `PriceCall`,
  `settle_price_calls`, `hide_price_calls`, `set_price_stops`.
- `web/src/features/plant/outage/price-stops.tsx` — the folded group and the switch.

## How it works

1. From complete final prices for tomorrow until midnight, each eligible plant is decided in a
   read snapshot: hours at or below its limit with the sun above ten degrees. Days without an
   hour at or below `HIGHEST_LIMIT` are skipped. The limit is learned from hours that stood, at
   most 2 % of `rated_power_mw`: panel power where no inverter power is stated.
2. Under the plant lock the facts are read again; if they moved, the next cycle decides anew.
   `settle_price_calls` then keeps one planned `price` record for each unbroken run of hours and
   revises, cancels or adds records when price, pay, limit or switch changes. Decided plants are
   remembered in the process only; after a restart all are decided again and nothing is written
   twice.
3. The records reach figures, mails, workbooks and scores like a person's planned stop. Rounds
   are never recalculated for them: the zeros are laid over at read time, so the plan-hour figure
   holds only records made before the plan deadline.
4. The Forecast shows `price_awaited` while the prices of tomorrow may still zero hours.

## Must hold

- **Who:** the plant's own pay record must say market pay that day; the public support register
  can only speak against it. Unknown and fixed pay are never called.
- **A person wins:** any change by a person makes the record the firm's own
  (`automatic=False`); hours a person planned, changed or removed are left alone. A person's plan
  takes its hours from the system's record in the same save.
- **Origin:** `created_by` is null and `IncidentRevision.snapshot["price_call"]` holds rule
  version, limit, pay and prices. `IncidentEvidence.called` marks these records, so any figure can
  be calculated with and without them; `IncidentRevision.created_at` tells since when.
- **Wrong stops stay:** a passed day shows and scores the called hours as they were told, also
  where the plant ran. Only the learning reads such hours.
- **Hidden only while called:** the learning skips the hours in which the plant stood, as for any
  full stop. Once the switch is off or the pay unknown, the records get `read_by_learning` and the
  learning reads them again: hidden stops without zeros make a forecast worse than no rule.
- **No questions:** these records need no receipt, ask nothing while they run and explain a
  proven stop around them unless one of its hours cost more than 500 TL/MWh.
