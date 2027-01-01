# Error cost

Monthly [imbalance and KÜPST estimates](../MARKET.md#what-an-error-costs) for licensed Turkish solar plants.

## Where

- `src/pyracast/plants/error_cost_month.py` — `plant_month_error_cost` calculation.
- `src/pyracast/plants/error_cost_workbook.py` — downloadable Excel error-cost workbook.
- `src/pyracast/market_rules/support_prices.py` — what a supported plant is paid per MWh in an
  hour, or why not; `dollar_rates.py` keeps the central bank's daily rates.
- `tests/fixtures/settlement_cases.json` — hours priced from the law, without our code. The server
  (`tests/test_settlement_cases.py`) and the public calculators
  (`web/tests/settlement-cases.spec.ts`) must both match every case.

## How it works

1. For Istanbul plants without storage, read [Comparison](forecast-and-comparison.md),
   [final plans](epias-collection.md), prices, direction and dated rates in one snapshot.
   Recompute on each request. First KGÜP stands for sales in imbalance.
2. Keep the first KGÜP scenario until last KGÜP prices KÜPST on every compared day.
   With three or more compared days, exempt the newest two. Zero TL counts.
   With no comparisons, require a priced plan-only hour. Screen, workbook and API
   (`kupst_plan`) share one monthly choice. Match meter basis and UTC start.
   Stored plans survive disconnection if the meter code still matches.
   Sum units before checking size and applying tolerance. An implausible hour excludes
   the entire final day. With multiple units, mark the pooled plan charge
   as a lower bound under common rates and omit its forecast difference.
3. Each line pairs forecast and plan on its own priced daylight hours. Keep plan-only hours
   separate when forecasts are missing or renewing. Group counts cover the union.
   During backfill only covered hours contribute. An absent plan leaves its line blank.
4. Sum signed costs and forecast minus plan at full precision. Round half-up to whole TL
   on screen and kuruş in the default API and workbook.

## Must hold

- Resolve offer limits by Istanbul delivery day, even on D−1. Absent or ended SMF limits inherit that day's PTF ceiling and source. Preserve raw revisions. Check out-of-range prices and the balanced exception in [MARKET.md](../MARKET.md#what-an-error-costs).
- Amounts the official texts leave open (`imbalance_open`, [rule](../MARKET.md)) are priced and marked on the hour and on each total holding one. Totals include only common priced hours and stay absent without any.
- **Support price:** entered in Licence and sales or the console, never filled in by us, and shown
  to the workspace only. An unknown price is never read as zero, the market's or the law's. US cents
  count at the buying rate of the delivery day, or of the last bulletin up to ten days before.
  Ended days are asked for until read; one whose bulletin number is missing
  counts as unread for a week. `dollar_rate_unread` alarms after a day.
- Missing output, price, direction or rate and quarter-hour settlement stop both sums.
  Injection does not account for separate offtake or reserve adjustments.
- `cost_basis` and `billed_for` report production and dated sellers separately for
  compared hours and priced plan-only hours. Manual readings count as provisional. The overall `production_basis` still
  covers both groups. A billing span runs from the first to the last priced date
  within a seller segment. Gaps reduce coverage without splitting that span.
  Retrospective counts include only days with compared hours.
- **Outage vs curtailment pricing:** a curtailed reading or any overlap with a `grid` record
  prevents pricing both references because instructed MWh are unknown. Technical export limits
  (fault or maintenance) still compare and price.
- **Standalone 2027 scoring (`unpublished_2027`):** requires zero official schedule hours on
  any basis and explicit EPİAŞ nonpublication evidence for every metered day. Final plans do
  not alter that standalone scenario.

## Check

`tests/test_error_cost.py` covers corrections, coverage, query counts and workbook totals.
