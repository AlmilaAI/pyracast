# Error cost

Monthly [estimates](../MARKET.md#what-an-error-costs) for licensed Istanbul-zone plants without storage.

## Where

- `src/pyracast/plants/error_cost_month.py` — `plant_month_error_cost` reads [Comparison](forecast-and-comparison.md), [last plans](epias-collection.md), prices, direction and dated rates in one snapshot per request.
- `src/pyracast/plants/error_cost_workbook.py` — Excel.
- `src/pyracast/plants/support_loss.py` — eligibility, coverage and the first observed national cut (`FIRST_CUT`).
- `src/pyracast/market_rules/support_prices.py` — hourly support price. `src/pyracast/market_rules/dollar_rates.py` tracks daily rates.

## How it works

1. **Imbalance** uses first KGÜP as sales.
2. **KÜPST** uses first KGÜP until last KGÜP prices every compared day. With three or more compared days exempt the newest two. Zero TL counts. Without comparisons require a priced plan-only hour. Screen, Excel and API share this monthly choice (`kupst_plan`).
3. **Lost support** always uses last KGÜP. Compare the same 15:30 forecast as if filed and unchanged. Before observed cuts, mark affected days since enactment unpriced. Missing last plan never proves nonfiling. Hide unknown and other schemes. Without a price, show potential excess separately. Wait for missing exchange rates.
4. Never combine lines. Pair each on common priced daylight hours, separating plan-only hours during forecast gaps or renewal. Support totals cover every priced hour, including forecast gaps. Compare only matched hours and keep their plan subtotal separate. Retrospective counts cover compared days only.
5. Recompute on settlement. Sum signed costs and forecast minus plan before rounding half-up to whole TL on screen and kuruş in API and Excel.

## Must hold

- Match UTC start and meter basis. Stored plans survive disconnection while meter codes match. Require all units together. Check combined size before tolerance. An implausible hour excludes the final day. Under common rates pooled plan charges are lower bounds. Omit KÜPST difference and both support comparisons.
- Resolve limits on delivery day even on D−1. Missing or ended SMF limits inherit PTF ceiling and source. Preserve raw revisions. Mark open imbalance amounts through totals.
- Support prices are private entries in Licence and sales or console. Convert cents at delivery-day buying rate or last bulletin within ten days. Retry unread ended days. Missing bulletin numbers count as unread for a week. `dollar_rate_unread` alarms after one day.
- Exclude curtailed readings and grid overlaps because instructed energy is unknown. Keep technical limits. Injection omits separate offtake and reserves. Manual readings remain provisional. Seller spans bridge unpriced gaps within a segment.
- Standalone 2027 requires no official schedules on any basis and explicit nonpublication on every metered day. Last plans still price support independently.

## Check

`tests/test_error_cost.py` covers corrections, isolation and exports. Only `tests/fixtures/settlement_cases.json` binds both server and public calculators. `tests/fixtures/support_loss_cases.json` checks support independently.
