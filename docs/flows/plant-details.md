# Plant details over time

Plant records (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- A change appends an immutable configuration revision holding meter point and production start; stale saves
  fail, name-only changes append none, and suspended plants refuse edits.
- Mounting and inverter AC live on each dated capacity row. While a plant holds one assumed fixed or tracking
  array across its rows, workspace admins can switch mounting and update total AC; once platform staff declare
  a layout, Technical details omits the mounting radio and refuses mounting overrides while keeping name, meter
  point, production start and AC editable.
- Before approval, edits stay on the submission and apply at approval.
- New configurations start uncalibrated and supersede open calibrations and prior meter jobs
  ([calibration](calibration.md)).
- EPİAŞ EIC codes live in the Settings EIC code panel ([epias-collection](epias-collection.md)). Proposed codes
  must pass format and check-character rules in web and server (`src/pyracast/eic.py`), except codes previously
  connected on that plant skip the check-character refusal; codes not starting with 40W only warn.
- `Plant.forecast_interval_minutes` (`15` or `60`, default `60`) saves via
  `PUT /plants/{id}/forecast-interval/` for workspace writers on active plants, independent of declaration,
  approval or `parameters_revision`, recording `FORECAST_INTERVAL_CHANGED`; non-writers and suspended plants
  read it inside Technical details.

## Capacity and layout
- Panel capacity, export limit (`> 0`, `0`, or unknown), inverter AC capacity, optional station count (1–100),
  panel arrays (`dc_share` summing to `1.000000`, placement, mount geometry or `other` note, bifacial and
  thermal fields), stations, inline storage, other generation and per-field provenance (`assumed`/`derived`)
  form one dated list saved whole as an immutable revision. Forecast issues, past-day requests and calibrations
  pin their revision.
- Workspace administrators manage dated rows via `POST /plants/{id}/capacity/`, keeping `0` export limits
  read-only, allowing unknown (`null`) export limits to be replaced with a positive number, and preserving
  declared arrays, storage, other generation and stations (breaking a full station-AC sum clears per-station AC
  only). Editing `export_limit_mw` or `inverter_capacity_mw` drops its `assumed` provenance. All roles read the
  in-force layout under Capacity.
- Platform administrators declare any row's layout on `/admin/plants/<region_id>/capacity/<entry>/layout/`
  (`DeclareLayout`), converting per-array DC powers via Hamilton largest-remainder (`dc_share` `derived`).
  `first_day` and `dc_capacity_mw` stay read-only there (before first approval, edit row 1 on Edit plant).
- Invalid edits fail on the field; stale edits fail when the row or its neighbours changed. A correction sets
  or clears station count.
- Saving a new revision supersedes open calibrations; repeating the list records nothing. Changing `Row.limits`
  on a scanned day restarts the outage scan and starts calibration history from that day; layout-only edits do
  neither.

## Licence and sales
- Licence status, powers, seller, commercial terms, scheme, milestone dates, grid level, consumer presence and
  consumption sites form an immutable dated `PlantRegime` revision with per-field provenance
  (`declared`, `derived`, `assumed`).
- Workspace admins manage rows via `POST /plants/{id}/regime/`; all roles read them under Settings **Licence
  and sales** (sub-tabs: **Forecast email**, **Technical details** with the location row, **Licence and sales**).
  Settings shows only product-read fields (`first_day`, `licence_kind`, `seller`/`seller_other`, `grid_level`,
  unlicensed `feeds_consumer_at_connection_point`, read-only 10-year purchase period); models, API and console
  keep all fields, redacting commercial terms and warnings for viewers. Omitted API fields preserve the
  corrected revision (or row in force on `first_day` for adds) and clear values invalidated by kind, seller or
  consumer changes; explicit `null` clears. Existing plants stay undeclared until saved.
- Unlicensed grid level defaults to `distribution` (`assumed`) with effective-date preview; only platform staff
  change it. Unlicensed rows record consumer presence and sites only when yes; licensed rows store neither sites
  nor unlicensed dates. The 10-year phase derives from `purchase_start` for `unlicensed_purchase`; warnings
  compute on read.
- Each workspace holds one `MarketParticipant` and non-overlapping `BalanceGroupMembership` periods on Members,
  summarized on **Licence and sales** for licensed plants when set. Multi-company workspaces are a later change.

## Display units
- `src/pyracast/plants/display_units.py` derives units from today's licence row (`unlicensed` →
  `kWh`/`kW`/`kWp`/`kW AC`; else `MWh`/`MW`/`MWp`/`MW AC`) and steps from `dc_capacity_mw` across four
  power-of-10 tiers (`>= 10`, `>= 0.1`, `>= 0.01`, `< 0.01` MW; MWh hourly steps `<= 0.001`). Statutory fields
  (`MWe`, `MWm`, `contract_power_kw`, `/MWh` fees) keep fixed units.
- API figures stay in MW/MWh; `PlantOutput`, `PerformanceOutput`, `PlantDaysOutput` and `ChangeRequestOutput`
  carry `display_units` (wire keys `hourly_step` and `hourly_decimals`). Open editors bind unit and decimals
  and guard ambiguous thousands separators.
- Interval displays, mails and Excel exports show fixed `hourly_decimals`; totals show fixed
  `summary_decimals` (summed unrounded and rounded once, so totals may differ from shown rows without
  adjustment or note). CSV cells omit trailing zeros: forecast energy uses `hourly_decimals`, 15-minute
  forecast mean power uses `summary_decimals` (hourly and fallback power stay full precision), and production
  uses storage scale (3 kWh, 6 MWh decimals). All surfaces round half away from zero from shifted decimal text.

## Location
- Service continues during a proposed move. Approval changes the site and requires renewed review.
  Never-approved plants without a Solcast site move immediately.
- A known location error warrants immediate suspension. A platform correction supersedes any pending
  move and returns the plant to review. Workers close obsolete jobs on claim or publication.
