# The forecast method

A plant's hourly generation, estimated from several Open-Meteo weather models and fitted to its own meter
readings. `src/pyracast/forecast_method/` holds the calculation; when and from which data a forecast is issued
is in [flows/forecast-issuance.md](flows/forecast-issuance.md).

## Conventions
- The method is a pure calculation: it imports no other part of Pyracast, reads no clock and gives the same
  result for the same inputs. A change to a released method registers a new version in
  `pyracast.forecast_method.method.VERSIONS`; past issues keep theirs. A version
  under evaluation goes in `pyracast.forecast_method.candidates.CANDIDATES`: the replay can run it and the
  morning never imports it.
- It computes the plant's declared arrays (`pyracast.forecast_method.contract.PanelArray`), fixed or on a
  horizontal single axis, in dated layouts (`pyracast.forecast_method.contract.DatedLayout`).
  `pyracast.forecast_method.method.choose_version` selects `open-blend-v4`, the usual version, for any
  computable layout; [the record](#by-the-record) decides which is issued.
  `open-blend-v2` (single default tracker `pyracast.forecast_method.method.OPEN_BLEND_V2_TRACKER`) and
  `open-blend-v3` stay registered to replay recorded issues under the legacy 2.0 MW boundary
  (`pyracast.forecast_method.analog.LEGACY_MIN_REFERENCE_MW`). A version built outside the package is
  listed in `pyracast.method_forecasts.replay_versions` for the replay. Declarations the method cannot model
  are refused before compute by one named status ([forecast-issuance.md](flows/forecast-issuance.md)).
- Days are plant-local, so daylight-saving days have 23 or 25 hours, and the plant facts in force apply per
  day.
- Four intervals stay independent: each measurement row carries its own (`15`, `30` or `60` minutes), the
  method calculates hourly, delivery follows the plant's, and market periods follow the contract.
- The DC per day is the capacity in service: the capacity rows scaled by the recorded partial outages of that
  day (`pyracast.incidents.capacity_in_service`). Meter
  hours of a partial outage or of an outage of unknown effect stay in the history; hours of a full outage
  are left out, of a planned one only those without production. The power cap per day comes from `pyracast.plants.layout.method_cap_mw` —
  `min(export_limit_mw, inverter_capacity_mw)` on `net_export` (using `export_limit_mw` when inverter
  capacity is unknown) and `inverter_capacity_mw` on `ac_generation` — and stays unchanged during partial
  outages, so near the cap the forecast assumes the stations still in service can reach it.
- Meter hours of an unrecorded [proven stop](flows/full-stops.md), dim hours beside the proof included, are
  left out once a later reading shows production, unless a battery or another source feeds the meter
  (`src/pyracast/method_forecasts/standing_hours.py`). Zeros of a plant that a person says was running are
  left out at once, and only that answer recomputes. An hour corrected to production is learnt. The issue
  records these spans for its replay.
- `measurement_basis` is not dated with capacity rows, so changing the meter point re-caps the whole history.
- An array's share is of the DC in service, so a partial outage counted in stations derates every array
  alike unless the caller passes a layout of the arrays still in service for the days one is out.
- All arrays share one power cap; per-inverter clipping on a multi-face plant (around 1% on
  clear days) is not modelled.
- Night hours are 0 MW. A daylight hour without an estimate is missing, never zero.
- A day that lacks members or history returns no hours and a status naming why
  (`src/pyracast/forecast_method/open_blend.py`). No forecast is issued from the physical chain alone: the
  meter history must reach the level thresholds (`pyracast.forecast_method.levels.MIN_METER_DAYS`,
  `MIN_METER_HOURS`, with the `METER_LAG_DAYS` lag). Under `open-blend-v4`, the analog and
  low-sun boundary is `pyracast.forecast_method.analog.MIN_REFERENCE_SHARE` of the target day's cap, for that
  day and its history; each historical day keeps its own cap for fitting, clipping, censoring and inversion.

## Levels and blend
- Each weather model gets its own level fitted against meter energy, and the levelled models are averaged with
  equal weights. An hour needs at least `pyracast.forecast_method.blend.MIN_MEMBERS` models.
- A target day D uses only meter readings up to D minus `pyracast.forecast_method.levels.METER_LAG_DAYS` and
  the level fitted on them, whatever day it is issued.
- Meter readings near the export limit (`pyracast.forecast_method.analog.PLATEAU_SHARE`) count as capped, not
  as true output.
- A median correction from the nearest historical hours follows the blend; under `open-blend-v4` a day with
  too little history (`pyracast.forecast_method.analog.MIN_HISTORY_HOURS`) is not issued.
- An issued day records its hourly output after each step with its daylight mask
  (`pyracast.forecast_method.contract.DayStages`), or is issued without them.

## By the record
`src/pyracast/shared_correction/` holds three versions. `open-blend-v5` issues the days with fewer than
`pyracast.method_forecasts.issue.LONG_RECORD_DAYS` counted days behind them. With more, `open-blend-v6` issues
tomorrow and `open-blend-v5-shared` today and the day after. Where one fails or withholds a day the next
answers: v6, v5-shared, `open-blend-v4`.
- `TOMORROW_VERSION` and `LONG_RECORD_VERSION` in `pyracast.method_forecasts.issue`, set to an earlier version,
  return every plant to it; stored days keep theirs. A release with
  `pyracast.method_forecasts.issue.UnknownVersionError` shows and mails later releases' days and computes one
  again only when its own capacity in service changes; an earlier one mails older figures, so there turn back
  only by `TOMORROW_VERSION`.
- `open-blend-v5` is the plain mean of two runs of one step, levels included: on the whole record, and on its
  last `pyracast.shared_correction.repaired_base.RECENT_DAYS` counted days. A day counts with three usable
  daylight hours for two weather models.
- The step is that of `open-blend-v4` with the first level also held for the days before it, and an eighth of
  the record's hours as neighbours, 30 to 300. Under
  `pyracast.shared_correction.repaired_base.MIN_SIMILAR_HOURS` hours the levelled blend is issued, so only a
  day without two models or two levels is refused.
- A mean level above `pyracast.method_forecasts.issue.MAX_MEAN_LEVEL` says that the declared power is too low,
  or a direction, unit or meter point wrong: the day is not issued.
- In an hour with stations recorded out its power cap is at most the inverter AC still in service
  (`pyracast.incidents.capacity_timeline.CapacityInService.inverter_ac_mw`). Without inverter AC on record, or
  with only panels out, the cap stays. `open-blend-v4` always keeps the full cap.
- `open-blend-v5-shared` adds the miss that decision trees learnt from other solar plants, as a share of the cap
  in service, held between zero and that cap. The trees read the weather models' cloudiness and disagreement,
  the sun, the forecast itself and how far `open-blend-v5` missed this plant's meter over the last 14 and 60
  days. An hour with the sun under 5 degrees or an input outside what they were fitted to, such as a DC-to-cap
  ratio outside 1.13 to 1.80, keeps `open-blend-v5`.
- `open-blend-v6` adds the ECMWF ensemble's mean power and the Met Office run to the models of `open-blend-v5`;
  the latter replaces the American model where held. It issues the mean of what trees and a small net make
  of that base; the net sees the whole day, each model's power and light, and the clouds.
- It waits for no [run](flows/weather-centres.md). One missing source changes the mix; without either source of
  light, or with an input outside what was learnt, it withholds the day.
- A version keeps its files for good, each named with its SHA-256 in the code. A new fit is a new version; a
  damaged file is refused.

## Weather-to-power chain
- GHI, DNI and DHI are means over the hour in W/m²; temperature and wind are instants at the hour's end, held
  for that hour. Missing wind uses 1 m/s; any other missing input blanks the hour.
- The sun's position is taken at six ten-minute midpoints per hour. The hourly GHI and DNI are shaped within
  the hour by the clear-sky profile, beam light is cut below the true horizon and diffuse light follows by
  closure.
- Each array's plane, cell temperature and DC power are computed on its own with its own module and thermal
  values, and only on the hours its layout is in force. The arrays' power is summed per ten-minute sub-step
  before the levels and the cap.
- A fixed plane keeps its orientation at night; a tracker lies flat. A tracker backtracks only when declared
  to; self-shading between fixed ground rows is not modelled. Rotation and transposition use the apparent
  zenith.
- The cell is heated by the array's effective irradiance, after the optical losses. A negative wind speed is
  refused on the days whose layout has an array whose heat loss depends on wind.
- Power is floored at zero, and the same chain on clear-sky light gives the reference the correction needs.
- At issuance, `src/pyracast/forecast_method/quarters.py` disaggregates each issued hour into four
  `"15"` quarters by uncapped five-minute clear-sky power share inside that hour, capping each quarter
  at the in-service limit with excess redistributed inside the hour so the four quarters sum exactly to
  the hour.
- The solar and irradiance code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares fixed and tracking arrays with pvlib's models composed in this sequence, and
  `tests/fixtures/forecast_method/` pins its results.
