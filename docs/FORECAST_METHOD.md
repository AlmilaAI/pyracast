# The forecast method

The forecast calculation: a plant's hourly generation estimated from several Open-Meteo weather models and
fitted to its own meter readings, delivered at 60 minutes by default or at 15 minutes when the plant chooses it
(falling back to the hourly figures when the selected issue has no quarters). `src/pyracast/forecast_method/`
holds the calculation; when and from which data a forecast is issued is in
[flows/forecast-issuance.md](flows/forecast-issuance.md).

## Conventions
- The method is a pure calculation: it imports no other part of Pyracast, reads no clock and gives the same
  result for the same inputs. A change to a released method registers a new version in
  `pyracast.forecast_method.method.VERSIONS`; past issues keep the version they were issued with. A version
  under evaluation goes in `pyracast.forecast_method.candidates.CANDIDATES`: the replay can run it and the
  morning never imports it.
- It computes the plant's declared arrays (`pyracast.forecast_method.contract.PanelArray`), fixed or on a
  horizontal single axis, in dated layouts (`pyracast.forecast_method.contract.DatedLayout`).
  `open-blend-v2`, `open-blend-v3` and `open-blend-v4` are registered in
  `pyracast.forecast_method.method.VERSIONS`; `pyracast.forecast_method.method.choose_version` selects
  `open-blend-v4` for every computable layout, while `open-blend-v2` (single default tracker
  `pyracast.forecast_method.method.OPEN_BLEND_V2_TRACKER`) and `open-blend-v3` remain registered for
  replaying recorded issues under the legacy 2.0 MW boundary
  (`pyracast.forecast_method.analog.LEGACY_MIN_REFERENCE_MW`).
  `pyracast.forecast_method.candidates.CANDIDATES` is empty when no version of this package is under
  evaluation; one built outside it is listed in `pyracast.method_forecasts.replay_versions`, which only the
  replay reads. Declarations the method cannot model are refused before compute by one named status
  ([forecast-issuance.md](flows/forecast-issuance.md)).
- Days are plant-local, so daylight-saving days have 23 or 25 hours, and the plant facts in force apply per
  day.
- Four intervals stay independent: each stored measurement row carries its own interval (`15`, `30` or `60`
  minutes), the forecast method calculates hourly, forecast delivery follows the plant's interval (`60` minutes
  by default, `15` minutes when chosen, or the hourly figures when the selected issue has no quarters), and
  market periods follow the published contract.
- The DC per day is the capacity in service: the capacity rows scaled by the recorded partial outages of that
  day (`pyracast.incidents.capacity_in_service`), carried by the input builder, not by the method. Meter
  hours of a partial outage or of an outage of unknown effect stay in the history; hours of a full outage
  are left out, of a planned one only those without production. The power cap per day comes from `pyracast.plants.layout.method_cap_mw` —
  `min(export_limit_mw, inverter_capacity_mw)` on `net_export` (using `export_limit_mw` when inverter
  capacity is unknown) and `inverter_capacity_mw` on `ac_generation` — and stays unchanged during partial
  outages, so near the cap the forecast assumes the stations still in service can reach it.
- Meter hours of a [proven stop](flows/full-stops.md) that nobody recorded are left out as well
  (`src/pyracast/method_forecasts/standing_hours.py`), dim hours beside the proof included, but only once a
  later reading shows production: while the plant stands nothing is left out, and an
  hour that a correction shows producing is learnt. The issue records these
  spans, so a replay reads them and not the decisions of its own day. A decision alone recomputes nothing.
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
  (`pyracast.forecast_method.analog.MIN_HISTORY_HOURS`) thresholds. Under `open-blend-v4`, the analog and
  low-sun boundary for each target local day is `pyracast.forecast_method.analog.MIN_REFERENCE_SHARE`
  (2 / 99.85, about 2 % of that target day's effective cap from `pyracast.plants.layout.method_cap_mw`),
  applied across that day and its history while each historical day retains its own cap for fitting,
  clipping, censoring and inversion.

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

## Versions under evaluation
`src/pyracast/shared_correction/` holds two versions that the morning does not issue. `open-blend-v5` can be
stored, and a late record recomputes such a day with it; only the replay runs `open-blend-v5-shared`.
- `open-blend-v5` is the plain mean of two runs of one step, levels included: on the whole record, and on its
  last `pyracast.shared_correction.repaired_base.RECENT_DAYS` counted days. A day counts with three usable
  daylight hours for two weather models. Up to that many days both runs are the same.
- The step is the one of `open-blend-v4` with the first level also held for the days before it, and an eighth of
  the record's hours as neighbours, between 30 and 300. Under
  `pyracast.shared_correction.repaired_base.MIN_SIMILAR_HOURS` hours the levelled blend is issued, so only a
  day without two models or two levels is refused.
- In an hour with stations recorded out its power cap is at most the inverter AC still in service
  (`pyracast.incidents.capacity_timeline.CapacityInService.inverter_ac_mw`). Without inverter AC on record, or
  with only panels out, the cap stays. `open-blend-v4` always keeps the full cap.
- `open-blend-v5-shared` adds the miss that decision trees learnt from other solar plants, as a share of the cap
  in service, held between zero and that cap. It needs two weather models that each have three usable daylight
  hours on 60 days; the 30 days above may come from a different pair each day. The trees read the weather
  models' cloudiness and disagreement, the sun, the forecast itself and how far `open-blend-v5` missed this
  plant's meter over the last 14 and 60 days, each day computed again as it stood then.
- An hour with the sun under 5 degrees, a needed input missing or an input outside what the trees were fitted
  to, such as a DC-to-cap ratio outside 1.13 to 1.80, keeps `open-blend-v5`.
- One version keeps one file of trees for good, named with its SHA-256 in
  `src/pyracast/shared_correction/correction_file.py`. A new fit is a new file and a new version; a changed or
  damaged file is refused.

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
- At issuance, `src/pyracast/forecast_method/quarters.py` disaggregates each issued hour into four
  `"15"` quarters by uncapped five-minute clear-sky power share inside that hour, capping each quarter
  at the in-service limit with excess redistributed inside the hour so the four quarters sum exactly to
  the hour while the hourly chain keeps six ten-minute sub-steps.
- The solar and irradiance code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares fixed and tracking arrays with pvlib's models composed in this sequence, and
  `tests/fixtures/forecast_method/` pins its results.
