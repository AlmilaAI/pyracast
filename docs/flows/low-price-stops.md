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

Before [offer close](../MARKET.md#clock), `tomorrow_curve` prices every offered hour of
tomorrow for confirmed market pay only, including after support ends. Sell at fee equality. A firm, learned or starting limit excludes equality. Off means no offer.
Forecast, file and mail keep production in energy units alongside the minimum and signed
sale lots. `src/pyracast/plants/offer.py` rounds the hourly sum to the nearest lot, halves up.
Only complete days supply the [24-row upload](../MARKET.md#hourly-offers) and clipboard.

In Comparison, `day_ahead_sales` takes the choice before close and dated fees even
for simulated history. Ignore subsequent automatic price stops. Score the offer at the
latest complete final prices, including corrections and late days. Without prices the
match is unknown. This estimates a fill without portfolio netting or rationing.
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
