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
- It models only a horizontal single-axis tracker with assumed geometry
  (`pyracast.forecast_method.contract.TrackerParams`); a plant with another mounting gets no forecast from it.
- Days are plant-local, so daylight-saving days have 23 or 25 hours, and the plant facts in force apply per
  day.
- The DC per day is the capacity in service: the capacity rows scaled by the recorded partial outages of that
  day (`pyracast.incidents.capacity_in_service`), carried by the input builder, not by the method. Meter
  hours of a partial outage or of an outage of unknown effect stay in the history; hours of a full outage
  are left out. The export cap stays the plant's export limit, so near the limit the forecast assumes the
  stations still in service can reach it.
- Night hours are 0 MW. A daylight hour without an estimate is missing, never zero.
- A day that lacks members or history returns no hours and a status naming why
  (`src/pyracast/forecast_method/open_blend.py`).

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
- Tracker rotation and transposition use the apparent zenith. Power is floored at zero, and the same chain on
  clear-sky light gives the reference the correction needs.
- The solar and irradiance code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares it with pvlib, and `tests/fixtures/forecast_method/` pins its results.
