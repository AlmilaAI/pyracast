# Error cost

Estimating monthly imbalance and KÜPST financial error cost for Turkish licensed solar plants
against first-filed KGÜP plans ([MARKET.md](../MARKET.md)).

## Where

- `src/pyracast/plants/error_cost_month.py` — `plant_month_error_cost` calculation.
- `src/pyracast/plants/error_cost_workbook.py` — downloadable Excel error-cost workbook.
- `src/pyracast/market_rules/support_prices.py` — what a supported plant is paid per MWh in an
  hour, or why not; `dollar_rates.py` keeps the central bank's daily rates.
- `tests/fixtures/settlement_cases.json` — hours priced from the law, without our code. The server
  (`tests/test_settlement_cases.py`) and the public calculators
  (`web/tests/settlement-cases.spec.ts`) must both match every one; add new cases there.

## How it works

1. For licensed plants in `Europe/Istanbul` without storage on record, `plant_month_error_cost`
   combines [Comparison](forecast-and-comparison.md) figures, stored PTF, SMF, system direction
   and the market rules in force on each Istanbul day, using first KGÜP as sales.
2. Each daylight hour counts once, comparing forecast and plan on the same priced hours (when
   only the forecast is missing or renewing, plan cost still shows separately).
3. Signed costs and `forecast - plan` deltas sum at full precision, rounding half-up to whole
   TL on screen and to kuruş in the default API response and workbook. All figures are
   estimates.

## Must hold

- Resolve offer limits by Istanbul delivery day, even on D−1. Absent or ended SMF limits inherit that day's PTF ceiling and source. Preserve raw revisions. Check out-of-range prices and the balanced exception in [MARKET.md](../MARKET.md#what-an-error-costs).
- Amounts the official texts leave open (`imbalance_open`, [rule](../MARKET.md)) are priced and marked on the hour and on each total holding one. Totals include only common priced hours and stay absent without any.

- **Support price:** entered in Licence and sales or the console, never filled in by us, and shown
  to the workspace only. An unknown price is never read as zero, the market's or the law's. US cents
  count at the buying rate of the delivery day, or of the last bulletin up to ten days before.
  Ended days are asked for until read; one whose bulletin number is missing
  counts as unread for a week. `dollar_rate_unread` alarms after a day.
- **Unpriced hours and settlement guard:** missing output, first plan, price, direction or rate
  leaves the hour unpriced; only priced hours determine the output basis, and missing readings
  reduce coverage. Quarter-hour settlement stops both sums.
- The estimate covers priced compared hours only. `cost_basis` and `billed_for` scope
  production and dated sellers independently for those hours and for priced plan-only
  hours. Manual readings count as provisional. The overall `production_basis` still
  covers both groups. A billing span runs from the first to the last priced date
  within a seller segment. Gaps reduce coverage without splitting that span.
  Retrospective counts include only days with compared hours.
- **Outage vs curtailment pricing:** a curtailed reading or any overlap with a `grid` record
  prevents pricing both references because instructed MWh are unknown. Technical export limits
  (fault or maintenance) still compare and price.
- **Standalone 2027 scoring (`unpublished_2027`):** requires zero official schedule hours on
  any basis and explicit EPİAŞ nonpublication evidence for every metered day.
