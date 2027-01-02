# Plant details over time

Versioned plant configuration, dated capacity/layout, licence/sales regimes, display units
and location changes.

## Where

- `src/pyracast/plants/capacity.py`, `regime.py`, `panel_care.py`, `display_units.py` —
  dated capacity/layout, `PlantRegime` (`FIELD_SCOPES`), panel/snow care and unit derivation.
- `src/pyracast/eic.py`, `src/pyracast/regions/` — EIC format/check-character validation and
  location moves.
- `web/src/features/plant/workspace/settings-section.tsx`, `region-settings.tsx` — Settings
  UI and location/map-URL editing (shared `web/src/features/portfolio/coordinate-field.tsx`).

## How it works

1. **Technical details:** edits append an immutable configuration revision holding meter point
   and production start (name-only edits append none; pre-approval edits stay on the
   submission; new configurations supersede prior meter jobs). Panel washing and snow-care
   answers share the Technical details revision (`panel_care.py`; tracker answers unlock when
   tracking arrays exist and stay editable afterwards).
2. **Capacity and layout (`capacity.py`):** panel capacity, export limit (`> 0`, `0` or
   unknown), inverter AC, optional station count, arrays, stations, inline storage, other
   generation and provenance (`assumed`/`derived`) save whole as one immutable dated revision
   pinned by forecasts and past-day requests. Platform operators declare layouts in the
   console (`DeclareLayout`), computing `dc_share` via Hamilton largest-remainder.
3. **Licence and sales (`regime.py`):** licence kind, powers, seller, scheme/end, purchase
   start, grid level and consumer presence save as immutable dated `PlantRegime` revisions.
   Omitted API fields inherit from the corrected revision (or the row in force on `first_day`
   for adds, 409 if that row changed) only while valid in the new regime's `FIELD_SCOPES`
   (out-of-scope fields are cleared, out-of-scope sent values refused), a support end and
   [price](error-cost.md) only while the scheme stays; explicit `null` clears.
4. **Display units (`display_units.py`):** API values stay in MW/MWh with `display_units`
   derived from today's licence row (kW/kWh for unlicensed, MW/MWh otherwise; licence `MWe`
   keeps its unit). All surfaces round half away from zero from shifted decimal text;
   intervals use `hourly_decimals`, totals use `summary_decimals`.
5. **Location:** `region-settings.tsx` accepts pasted map URLs or coordinate pairs via
   `coordinate-field.tsx` and links to a satellite map. Never-approved plants move
   immediately; approved plants keep serving during a proposed move and return to review on
   approval.

## Must hold

- **Concurrency and suspension:** stale technical, capacity or regime edits fail with 409;
  repeating an identical capacity list records nothing; suspended plants refuse technical
  edits.
- **Layout lock vs workspace edits:** workspace admins can switch mounting while one assumed
  array spans all rows; once platform staff declare a layout, Technical details hides
  mounting and refuses overrides while keeping name, meter point, production start and AC
  editable. Zero export limits stay read-only; unknown export limits become `null` again only
  for inverter-metered own-consumption plants. Missing inverter AC derives from stations or a
  neighbour; capacity edits below it require platform declaration.
- **Forecast interval:** workspace writers set `Plant.forecast_interval_minutes` on active
  plants independently of approval or `parameters_revision` (logging
  `FORECAST_INTERVAL_CHANGED`).
- **EIC and grid-level guards:** proposed EICs follow `src/pyracast/eic.py` (previously
  connected codes skip check-character refusal; non-40W codes only warn). Unlicensed grid
  level defaults to `distribution` (`assumed`) and only platform staff change it.
- **Location errors:** known location errors warrant immediate suspension; platform
  corrections supersede pending moves, return the plant to review, and workers close obsolete
  jobs on claim or publication.
