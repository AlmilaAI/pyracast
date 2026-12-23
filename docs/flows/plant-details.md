# Plant details over time

Plant records (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- Changes append an immutable configuration revision holding meter point and production start; stale saves fail,
  name-only edits append none, and suspended plants refuse edits.
- Mounting and inverter AC live on each dated capacity row. While one assumed fixed or tracking array spans all
  rows, workspace admins can switch mounting and edit total AC; once platform staff declare a layout, Technical
  details omits mounting and refuses overrides while keeping name, meter point, production start and AC editable.
- For inverter output, rows without an inverter AC take the present one as `derived`, which Capacity shows. A
  save is refused where such a row's panels or export limit are below it; platform staff then declare that row.
- Before approval, edits stay on the submission and apply at approval. New configurations start uncalibrated and
  supersede open calibrations and prior meter jobs ([calibration](calibration.md)).
- EPİAŞ EIC codes live in Settings ([epias-collection](epias-collection.md)), unseen while an unlicensed plant has
  neither a code nor a licensed period. Proposed codes must pass format and check-character rules
  (`src/pyracast/eic.py`), except codes previously connected on that plant skip the check-character refusal;
  non-40W codes only warn.
- Workspace writers set the forecast interval (`Plant.forecast_interval_minutes`) of active plants in Technical
  details, independent of declaration, approval or `parameters_revision`, recording
  `FORECAST_INTERVAL_CHANGED`; non-writers and suspended plants read it there.

## Capacity and layout
- Panel capacity, export limit (`> 0`, `0`, or unknown), inverter AC, optional station count (1–100), panel
  arrays (`dc_share` summing to `1.000000`, placement, mount geometry or `other`, bifacial/thermal fields),
  stations, inline storage, other generation and provenance (`assumed`/`derived`) form one dated list saved
  whole as an immutable revision. Forecasts, past-day requests and calibrations pin their revision.
- Workspace admins manage rows under Capacity, keeping `0` export limits read-only, letting
  unknown (`null`) export limits become positive, and preserving declared arrays, storage, other generation and
  stations (breaking a full station-AC sum clears per-station AC only). Editing `export_limit_mw` or
  `inverter_capacity_mw` drops `assumed`; an assumed inverter AC follows a changed permitted power.
  All roles read the in-force layout under Capacity.
- Platform admins declare any row's layout in the console (`DeclareLayout`), converting per-array DC powers
  via Hamilton largest-remainder (`dc_share` `derived`). `first_day` and `dc_capacity_mw` stay read-only there
  (before first approval, edit row 1 on Edit plant).
- Invalid edits fail on the field; stale edits fail when the row or its neighbours changed. A correction sets
  or clears station count. Saving a new revision supersedes open calibrations; repeating the list records
  nothing. Changing `Row.limits` on a scanned day restarts outage scans and starts calibration history from that
  day; layout-only edits do neither, but station powers restart scans of days with stations out.

## Licence and sales
- Licence status, powers, seller, commercial terms, scheme, milestone dates, grid level, consumer presence and
  consumption sites form an immutable dated `PlantRegime` revision with provenance (`declared`, `derived`,
  `assumed`).
- Workspace admins edit and all roles read Settings **Licence and sales** (sub-tabs: **Forecast email**,
  **Technical details** with location, **Licence and sales**). Settings shows product-read fields
  (`first_day`, `licence_kind`, `seller`/`seller_other`, `grid_level`, unlicensed
  `feeds_consumer_at_connection_point`, read-only 10-year phase), and the add form starts from the row in
  force on `first_day` so untouched fields never send `null`; models, API and console keep all fields,
  redacting commercial terms and warnings for viewers. Existing plants stay undeclared until saved.
- Omitted API fields inherit from the corrected revision (or row in force on `first_day` for adds, 409 if that
  row changed); explicit `null` clears, and a sent `consumption_sites` list replaces the stored list whole.
  A change also clears omitted fields that no longer apply (`src/pyracast/plants/regime.py`); a declared grid
  level stays.
- Unlicensed grid level defaults to `distribution` (`assumed`); only platform staff change it. The 10-year phase
  derives from `purchase_start` for `unlicensed_purchase`; warnings compute on read.
- Each workspace holds one `MarketParticipant` and non-overlapping `BalanceGroupMembership` periods, edited by
  admins on **Licence and sales** of a licensed plant. Multi-company workspaces are a later change.

## Display units
- `src/pyracast/plants/display_units.py` derives units from today's licence row (`unlicensed` →
  `kWh`/`kW`/`kWp`/`kW AC`; else `MWh`/`MW`/`MWp`/`MW AC`) and steps from `dc_capacity_mw`. Statutory
  fields (`MWe`, `MWm`, `contract_power_kw`, `/MWh` fees) keep fixed units.
- API figures stay in MW/MWh and carry `display_units`. Open editors bind unit and decimals and guard
  ambiguous thousands separators.
- Interval displays, mails and Excel exports use fixed `hourly_decimals`; totals use fixed `summary_decimals`
  (summed unrounded and rounded once, so totals may differ from shown rows without note). Browser downloads
  show 15-minute mean power with `summary_decimals`, omit it for whole hours, and show recorded capacities as
  entered. All surfaces round half away from zero from shifted decimal text.

## Location
- Service continues during a proposed move; approval moves the site and requires renewed review. Never-approved
  plants without a Solcast site move immediately.
- Known location errors warrant immediate suspension. Platform corrections supersede pending moves and return
  the plant to review; workers close obsolete jobs on claim or publication.
