# Month calculator

Pricing a visitor's own month of sale, plan and output in the browser at
`/tr/hesapla/sapma-maliyeti/` and `/deviation-cost/`, from public price files.

## Where

- `src/pyracast/market_rules/months.py` — one price file per Istanbul month, beside the
  [market rates](publishing.md#market-rates).
- `web/src/lib/content/market-month.ts` — `/market-month/YYYY-MM/` from those files.
- `web/src/features/public-site/instruments/deviation/` — page; `months.ts` holds its state,
  `model.ts` the calculation.

## How it works

1. Except during restore holds, the dispatcher reconciles all months every five minutes and
   retries a failure after one. Each file carries its checksum and check time; a matching
   `.check` renews its freshness.
2. The web server reads only files and refuses corrupt ones and checks older than 15 minutes.
   In a month's first hour a missing file answers 404 with `awaited`, shown as no prices yet.
3. The page keeps verified prices with their date until newer ones arrive. Each answer's
   `servedAt` also moves the running month and the month list on, never the device's clock.

## Must hold

- Visitors' figures never leave the browser.
- Figures, plant, fault band, drafts, errors and price expiry live in one record per month;
  no month may change another's bill.
- A month is settled only with complete hourly coverage.
- Browser and server code agree on `tests/fixtures/settlement_cases.json`.

## Check

Watch dispatcher failures and `pyracast report_market_coverage`. Release and restore run
`pyracast publish_market_rules` before reopening; then compare `/market-rules.json` with the
[dated limits](../MARKET.md#what-an-error-costs).
