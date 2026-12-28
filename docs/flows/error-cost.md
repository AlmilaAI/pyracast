# Error cost

- For licensed plants in `Europe/Istanbul` without storage on record, `plant_month_error_cost`
  (`src/pyracast/plants/error_cost_month.py`) estimates imbalance and KÜPST from [Comparison](forecast-and-comparison.md),
  stored PTF, SMF and direction and the market rules in force on each Istanbul day. The first KGÜP stands in for sales.
- Each daylight hour counts once. Compare both references on the same hours. If only the forecast is missing or
  awaiting renewal, show the plan cost separately. Missing output, first plan, price, direction or rate leaves
  the hour unpriced. Only priced hours determine the output basis. A missing reading reduces
  coverage. Quarter-hour settlement stops both sums.
- An outage marks the day and hour independently. A curtailed reading or any overlap with a `grid` record
  prevents pricing both references because instructed MWh are unknown. A technical export limit from a fault or
  maintenance still allows comparison and pricing.
- Standalone 2027 forecast scoring (`unpublished_2027`) requires zero official schedule hours on any basis and
  explicit EPİAŞ nonpublication evidence for every metered day.
- Sum each signed cost and calculate forecast minus plan at full precision. Round half up to whole TL for the
  screen and to kuruş for the default API response and workbook. All figures are estimates.
