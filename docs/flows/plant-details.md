# Plant details over time

Plant records (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- Changes append an immutable configuration revision holding meter point and production start; stale saves fail,
  name-only edits append none, and suspended plants refuse edits.
- Mounting and inverter AC live on each dated capacity row. While one assumed fixed or tracking array spans all
  rows, workspace admins can switch mounting and edit total AC; once platform staff declare a layout, Technical
  details omits mounting and refuses overrides while keeping name, meter point, production start and AC editable.
- Before approval, edits stay on the submission and apply at approval. New configurations start uncalibrated and
  supersede open calibrations and prior meter jobs ([calibration](calibration.md)).
- EPİAŞ EIC codes live in Settings ([epias-collection](epias-collection.md)). Proposed codes must pass format
  and check-character rules (`src/pyracast/eic.py`), except codes previously connected on that plant skip the
  check-character refusal; non-40W codes only warn.
- `Plant.forecast_interval_minutes` (`15` or `60`, default `60`) saves via
  `PUT /plants/{id}/forecast-interval/` for workspace writers on active plants, independent of declaration,
  approval or `parameters_revision`, recording `FORECAST_INTERVAL_CHANGED`; non-writers and suspended plants
  read it in Technical details.

## Capacity and layout
- Panel capacity, export limit (`> 0`, `0`, or unknown), inverter AC, optional station count (1–100), panel
  arrays (`dc_share` summing to `1.000000`, placement, mount geometry or `other`, bifacial/thermal fields),
  stations, inline storage, other generation and provenance (`assumed`/`derived`) form one dated list saved
  whole as an immutable revision. Forecasts, past-day requests and calibrations pin their revision.
- Workspace admins manage rows via `POST /plants/{id}/capacity/`, keeping `0` export limits read-only, letting
  unknown (`null`) export limits become positive, and preserving declared arrays, storage, other generation and
  stations (breaking a full station-AC sum clears per-station AC only). Editing `export_limit_mw` or
  `inverter_capacity_mw` drops `assumed`. All roles read the in-force layout under Capacity.
- Platform admins declare any row's layout on `/admin/plants/<region_id>/capacity/<entry>/layout/`
  (`DeclareLayout`), converting per-array DC powers via Hamilton largest-remainder (`dc_share` `derived`).
  `first_day` and `dc_capacity_mw` stay read-only there (before first approval, edit row 1 on Edit plant).
- Invalid edits fail on the field; stale edits fail when the row or its neighbours changed. A correction sets
  or clears station count. Saving a new revision supersedes open calibrations; repeating the list records
  nothing. Changing `Row.limits` on a scanned day restarts outage scans and starts calibration history from that
  day; layout-only edits do neither.

## Licence and sales
- Licence status, powers, seller, commercial terms, scheme, milestone dates, grid level, consumer presence and
  consumption sites form an immutable dated `PlantRegime` revision with provenance (`declared`, `derived`,
  `assumed`).
- Workspace admins edit via `POST /plants/{id}/regime/`; all roles read Settings **Licence and sales**
  (sub-tabs: **Forecast email**, **Technical details** with location, **Licence and sales**). Settings shows
  product-read fields (`first_day`, `licence_kind`, `seller`/`seller_other`, `grid_level`, unlicensed
  `feeds_consumer_at_connection_point`, read-only 10-year phase), and the add form starts from the row in force
  on `first_day` so untouched fields never send `null`; models, API and console keep all fields, redacting
  commercial terms and warnings for viewers. Existing plants stay undeclared until saved.
- Omitted API fields inherit from the corrected revision (or row in force on `first_day` for adds, 409 if that
  row changed); explicit `null` clears, and a sent `consumption_sites` list replaces the stored list whole.
  Explicit changes clear inapplicable omitted fields: `licence_kind` clears licensed powers or unlicensed
  dates, consumer presence/sites, assumed (not declared) `grid_level` and disallowed `scheme` (plus details);
  `seller` clears aggregator fields, `seller_other` or commercial terms (`imbalance_cost_share_pct`,
  `seller_fee_per_mwh`, `seller_fee_currency`); clearing `seller_fee_per_mwh` clears `seller_fee_currency`;
  changing/clearing `scheme` clears inapplicable `scheme_other`, `scheme_version`, `scheme_ends_on`,
  `has_scheme_addition` and `scheme_addition`; clearing `has_scheme_addition` clears `scheme_addition`;
  `feeds_consumer_at_connection_point` != `true` clears `consumption_sites`.
- Unlicensed grid level defaults to `distribution` (`assumed`) with effective-date preview; only platform staff
  change it. The 10-year phase derives from `purchase_start` for `unlicensed_purchase`; warnings compute on read.
- Each workspace holds one `MarketParticipant` and non-overlapping `BalanceGroupMembership` periods on Members,
  shown on **Licence and sales** for licensed plants when set. Multi-company workspaces are a later change.

## Display units
- `src/pyracast/plants/display_units.py` derives units from today's licence row (`unlicensed` →
  `kWh`/`kW`/`kWp`/`kW AC`; else `MWh`/`MW`/`MWp`/`MW AC`) and steps from `dc_capacity_mw` across four
  power-of-10 tiers (`>= 10`, `>= 0.1`, `>= 0.01`, `< 0.01` MW; MWh hourly steps `<= 0.001`). Statutory fields
  (`MWe`, `MWm`, `contract_power_kw`, `/MWh` fees) keep fixed units.
- API figures stay in MW/MWh; `PlantOutput`, `PerformanceOutput`, `PlantDaysOutput` and `ChangeRequestOutput`
  carry `display_units` (`hourly_step`, `hourly_decimals`). Open editors bind unit and decimals and guard
  ambiguous thousands separators.
- Interval displays, mails and Excel exports use fixed `hourly_decimals`; totals use fixed `summary_decimals`
  (summed unrounded and rounded once, so totals may differ from shown rows without note). CSV omits trailing
  zeros: forecast energy uses `hourly_decimals`, 15-minute mean power uses `summary_decimals` (hourly/fallback
  power stay full precision), and production uses storage scale (3 kWh, 6 MWh decimals). All surfaces round half
  away from zero from shifted decimal text.

## Location
- Service continues during a proposed move; approval moves the site and requires renewed review. Never-approved
  plants without a Solcast site move immediately.
- Known location errors warrant immediate suspension. Platform corrections supersede pending moves and return
  the plant to review; workers close obsolete jobs on claim or publication.
