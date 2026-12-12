# The forecast method

The forecast customers see: a plant's hourly generation estimated from several Open-Meteo weather models and
fitted to its own meter readings. `src/pyracast/forecast_method/` holds the calculation; when and from which
data a forecast is issued is in [flows/forecast-issuance.md](flows/forecast-issuance.md).

## Conventions
- The method is a pure calculation: it imports no other part of Pyracast, reads no clock and gives the same
  result for the same inputs. A change to a released method registers a new version in
  `pyracast.forecast_method.method.VERSIONS`; past issues keep the version they were issued with. A version
  under evaluation goes in `pyracast.forecast_method.candidates.CANDIDATES`: the replay can run it and the
  morning never imports it.
- It computes the plant's declared arrays (`pyracast.forecast_method.contract.PanelArray`), fixed or on a
  horizontal single axis, in dated layouts (`pyracast.forecast_method.contract.DatedLayout`). Both
  `open-blend-v2` and `open-blend-v3` are registered in `pyracast.forecast_method.method.VERSIONS`;
  `pyracast.forecast_method.method.choose_version` selects `open-blend-v2` when every dated layout is the
  single default tracker (`pyracast.forecast_method.method.OPEN_BLEND_V2_TRACKER`) and `open-blend-v3` for
  every other computable layout. `pyracast.forecast_method.candidates.CANDIDATES` holds only versions under
  evaluation and is empty when none is running. Declarations the method cannot model are refused before
  compute by one named status ([forecast-issuance.md](flows/forecast-issuance.md)).
- Days are plant-local, so daylight-saving days have 23 or 25 hours, and the plant facts in force apply per
  day.
- The DC per day is the capacity in service: the capacity rows scaled by the recorded partial outages of that
  day (`pyracast.incidents.capacity_in_service`), carried by the input builder, not by the method. Meter
  hours of a partial outage or of an outage of unknown effect stay in the history; hours of a full outage
  are left out. The power cap per day comes from `pyracast.plants.layout.method_cap_mw` —
  `min(export_limit_mw, inverter_capacity_mw)` on `net_export` (using `export_limit_mw` when inverter
  capacity is unknown) and `inverter_capacity_mw` on `ac_generation` — and stays unchanged during partial
  outages, so near the cap the forecast assumes the stations still in service can reach it.
- `measurement_basis` is not dated with capacity rows, so changing the meter point re-caps the whole history.
- An array's share is of the DC in service, so a partial outage counted in stations derates every array
  alike unless the caller passes a layout of the arrays still in service for the days one is out.
- All arrays share the plant's one power cap; per-inverter clipping on a multi-face plant (around 1% on
  clear days) is not modelled.
- Night hours are 0 MW. A daylight hour without an estimate is missing, never zero.
- A day that lacks members or history returns no hours and a status naming why
  (`src/pyracast/forecast_method/open_blend.py`). No first forecast is issued from the physical chain alone
  before meter history reaches both the level (`pyracast.forecast_method.levels.MIN_METER_DAYS`,
  `MIN_METER_HOURS`, with the `METER_LAG_DAYS` lag) and analog
  (`pyracast.forecast_method.analog.MIN_HISTORY_HOURS`) thresholds, and a plant whose reference power stays
  below `pyracast.forecast_method.analog.MIN_REFERENCE_MW` (2.0 MW, roughly 2.5 MW DC) never issues.

## Levels and blend
- Each weather model gets its own level fitted against meter energy, and the levelled models are averaged with
  equal weights. An hour needs at least `pyracast.forecast_method.blend.MIN_MEMBERS` models.
- A target day D uses only meter readings up to D minus `pyracast.forecast_method.levels.METER_LAG_DAYS` and
  the level fitted on them, whatever day it is issued.
- Meter readings near the export limit (`pyracast.forecast_method.analog.PLATEAU_SHARE`) count as capped, not
  as true output.
- A median correction from the nearest historical hours follows the blend; with too little history
  (`pyracast.forecast_method.analog.MIN_HISTORY_HOURS`) the day is not issued.
- An issued day records its hourly output after each step with its daylight mask
  (`pyracast.forecast_method.contract.DayStages`), so neighbouring steps can be compared; when they cannot be
  computed the day is still issued without them.

## Weather-to-power chain
- GHI, DNI and DHI are means over the hour in W/m²; temperature and wind are instants at the hour's end, held
  for that hour. Missing wind uses 1 m/s; any other missing input blanks the hour.
- The sun's position is taken at six ten-minute midpoints per hour. The hourly GHI and DNI are shaped within
  the hour by the clear-sky profile, beam light is cut below the true horizon and diffuse light follows by
  closure.
- Each array's plane, cell temperature and DC power are computed on its own with its own module and thermal
  values, and only on the hours its layout is in force. The arrays' power is summed per ten-minute sub-step
  before the levels and the cap; a plane's light, angle or temperature is never averaged across arrays.
- A fixed plane keeps its orientation at night; a tracker lies flat. A tracker backtracks only when declared
  to; self-shading between fixed ground rows is not modelled. Rotation and transposition use the apparent
  zenith.
- The cell is heated by the array's effective irradiance, after the optical losses. A negative wind speed is
  refused on the days whose layout has an array whose heat loss depends on wind.
- Power is floored at zero, and the same chain on clear-sky light gives the reference the correction needs.
- The solar and irradiance code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares fixed and tracking arrays with pvlib's models composed in this sequence, and
  `tests/fixtures/forecast_method/` pins its results.
