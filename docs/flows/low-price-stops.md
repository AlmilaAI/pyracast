# Stops at low prices

For [market pay](../PLANTS.md) below grid cost, standing earns more.

## Where

- `src/pyracast/method_forecasts/price_stops.py` uses `price_stop_limits.py` and
  `price_stop_rule.py` for offers and stops, with readings through D−2.
- `price_stop_runtime.py` dispatches `enter_price_stops`.
- `src/pyracast/incidents/price_calls.py` and `operations.py` settle calls and save choices.
- `web/src/features/plant/outage/price-stops.tsx` shows controls and costs.

## How it works

From complete final prices until midnight, call tomorrow’s hours with sun above ten degrees.

- **Firm.** Its `own_limit` overrides any pay across all daylight hours.
- **Fee.** Below the [grid fee](publishing.md#market-rates) (unknown grid takes the lower)
  even if running. Live days before `STARTS_ON` have none.
- **Learned.** A higher limit up to `highest_limit` from standing (2% of `rated_power_mw`)
  on two market-paid dates. Running there ends it.
- **Starting.** Without a fee, `STARTING_LIMIT` until the plant runs.

Each run becomes one planned `price` outage, withdrawn if eligibility ends.
Apply zeros at read time without recalculation, at filing only if known then.
Forecast shows `price_awaited` until prices arrive.

`price_stop_past.py` (`PYRACAST_PRICE_STOP_PAST` empty, `measured` or `all`) fills days
without live rounds nightly and before first forecast. Planned calls require prices and
choice by filing. Untold stops teach only (`ONLY_SEEN`).

Automatic mode shows the fee and last year's loss (fed-in MWh × fee shortfall).
Ten fully read days running through calls prompt a pay check.

## Day-ahead sales

Before [close](../MARKET.md#clock), `safe_hourly_offer` prices tomorrow under confirmed market
pay, including expired support. Sell at fee equality, strictly above firm, learned or starting
limits. Off disables offers. Failures log once and leave forecasts intact.

Only complete days supply signed lots (hourly MWh rounded half up) for copying and
[upload](../MARKET.md#hourly-offers). Suppress uploads for aggregators or another market-paid
plant in the workspace. Forecast flags missing grid levels for editors.

`day_ahead_sales` prices live days from `OFFERS_FROM` using pre-close choices and fees.
Recalculations follow past stops. Compare unrounded MWh against complete final prices,
zero below minimum. Later stops retain marks only. Missing prices defer scores.
Check `tests/test_day_ahead_offer.py`.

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
