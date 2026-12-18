# Plant details over time

Plant records (`src/pyracast/plants/`, `src/pyracast/regions/`).

## Technical details
- A change appends an immutable configuration revision holding meter point and production start; a
  save read at an older revision is refused, a name-only change appends none, and a suspended plant refuses
  every edit.
- Mounting and inverter AC capacity live on each dated capacity row rather than on the configuration. While a
  plant still holds a single assumed fixed or tracking array across its rows, workspace administrators can
  switch between fixed and tracking and update total AC from Technical details; once a platform administrator
  declares a layout on the console, Technical details omits the mounting radio and refuses mounting overrides
  while keeping name, meter point, production start and AC editable.
- While the location awaits approval, edits wait in the plant's submission and apply at approval.
- A new configuration starts uncalibrated and supersedes open calibration runs and the previous
  configuration's meter jobs ([calibration](calibration.md)).
- The plant's EPİAŞ EIC code is not a technical detail: workspace administrators manage it in the Settings EIC
  code panel, separate from technical details saves ([epias-collection](epias-collection.md)). A proposed code
  must pass the code's own rules (characters, length, shape, check character) in the web field and again on the
  server (`src/pyracast/eic.py`), so a mistyped code never reaches the EPİAŞ lookup; a code previously connected
  on that plant skips the check-character refusal when proposed again. A code not starting with 40W draws only a
  warning, since no evidence shows that every Turkish plant code does.

## Capacity and layout
- Panel capacity, export limit (`> 0`, `0`, or unknown), inverter AC capacity, optional station count (1–100),
  panel arrays (`dc_share` summing to `1.000000`, placement, mount geometry or `other` note, bifacial and
  thermal fields), stations, inline storage, other generation and per-field provenance (`assumed`/`derived`)
  form one dated list saved whole as an immutable revision. Forecast issues, past-day requests and calibrations
  pin their revision.
- Workspace administrators manage dated rows via `POST /plants/{id}/capacity/`, keeping a `0` export limit
  read-only while allowing an unknown (`null`) export limit to be replaced with a positive number (leaving it
  blank preserves `null`), and preserving declared arrays, storage, other generation and stations (if a
  station-count or AC edit breaks a full station-AC sum, per-station AC clears while names, makes and total
  stand). Whenever a workspace edit changes `export_limit_mw` or `inverter_capacity_mw`, that key is dropped
  from the row's `assumed` provenance. All roles read the in-force layout under Capacity.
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
  consumption sites form a dated list saved whole as an immutable `PlantRegime` revision with `declared`,
  `derived` or `assumed` provenance per field.
- Workspace administrators manage dated rows via `POST /plants/{id}/regime/`; all roles read them under
  Settings **Licence and sales**, with commercial terms and management warnings redacted for workspace viewers.
  Existing plants stay undeclared until saved.
- Unlicensed grid level defaults to `distribution` (`assumed`) and only platform administrators may change it
  on the console. Unlicensed plants ask whether the plant feeds a consumer at its connection point and allow
  consumption sites only when yes; licensed plants store neither sites nor unlicensed dates.
- The 10-year unlicensed purchase phase derives from `purchase_start` when the scheme is `unlicensed_purchase`;
  regulatory warnings compute on read without blocking saves.
- Each workspace holds one `MarketParticipant` and non-overlapping dated `BalanceGroupMembership` periods on
  the Members page, summarized under Settings **Licence and sales** for licensed plants. A workspace spanning
  two companies is a later change.

## Display units
- `src/pyracast/plants/display_units.py` derives display units from today's in-force licence row
  (`unlicensed` → `kWh`/`kW`/`kWp`/`kW AC`; `licensed` or `not_recorded` → `MWh`/`MW`/`MWp`/`MW AC`) and
  steps from today's `dc_capacity_mw` across four power-of-10 tiers (`>= 10`, `>= 0.1`, `>= 0.01`, `< 0.01` MW;
  MWh hourly steps stay at `<= 0.001`). Statutory fields (`MWe`, `MWm`, `contract_power_kw`, `/MWh` fees) keep
  their fixed units.
- API figures stay in MW/MWh; `PlantOutput`, `PerformanceOutput`, `PlantDaysOutput` and `ChangeRequestOutput`
  carry `display_units`. Open editors bind their input unit and guard ambiguous thousands separators.

## Location
- Service continues during a proposed move. Approval changes the site and requires renewed review.
  Never-approved plants without a Solcast site move immediately.
- A known location error warrants immediate suspension. A platform correction supersedes any pending
  move and returns the plant to review. Workers close obsolete jobs on claim or publication.
