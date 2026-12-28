# Error cost

- For licensed plants in `Europe/Istanbul` without storage on record, `plant_month_error_cost`
  (`src/pyracast/plants/error_cost_month.py`) computes monthly imbalance and deviation (KÜPST) costs on the fly from
  `production_comparison`, stored PTF/SMF/system direction, `market_rules` rates for each Istanbul day, and outage
  revision history at D−1 09:00 (`select_incidents_from_revisions` and `select_pinned_incidents_from_revisions`).
  Nothing is stored.
- Every daylight hour falls into one group in order: **not calculated** (missing output, first plan, price/direction or
  rate, curtailed output, any part of an hour under a grid limit, or `grid` outage), **outage** (full stop or outage state changed after D−1 09:00 — plan cost
  only, no forecast comparison), **no forecast** (plan cost only), or **compared** (plan vs morning forecast and
  difference).
- Standalone 2027 forecast scoring (`unpublished_2027`) activates only when zero official schedule hours exist on any
  basis and every metered day has explicit EPİAŞ nonpublication evidence.
- Imbalance and KÜPST sums are kept separate, rounded once from full precision to whole TL on screen and kuruş in the
  three-sheet workbook (`src/pyracast/plants/error_cost_workbook.py`). Quarter-hour settlement stops both sums until
  implemented.
