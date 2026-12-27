# The forecast method

A plant's hourly generation, estimated from several Open-Meteo weather models and fitted to its own meter
readings. `src/pyracast/forecast_method/` holds the calculation; when and from which data a forecast is issued
is in [flows/forecast-issuance.md](flows/forecast-issuance.md).

## Conventions
- The method is a pure calculation: it imports no other part of Pyracast, reads no clock and gives the same
  result for the same inputs. A change to a released figure requires a new version. Past issues keep theirs.
  A change that leaves every figure bit for bit equal registers no version.
- It computes the plant's declared arrays (`pyracast.forecast_method.contract.PanelArray`), fixed or on a
  horizontal single axis, in dated layouts (`pyracast.forecast_method.contract.DatedLayout`).
  Unsupported declarations are refused before compute by one named status ([forecast-issuance.md](flows/forecast-issuance.md)).
- Days are plant-local, so daylight-saving days have 23 or 25 hours; the plant facts apply per day.
- Four intervals stay independent: each measurement row carries its own (`15`, `30` or `60` minutes), the
  method calculates hourly, delivery follows the plant's, and market periods follow the contract.
- The DC of a past day is the capacity in service: the capacity rows scaled by that day's recorded partial
  outages (`pyracast.incidents.capacity_in_service`). A forecast day is calculated for the whole plant;
  [what is out](#a-part-of-the-plant-out) is laid on the result. Meter
  hours of a partial outage or of an outage of unknown effect stay in the history; hours of a full outage
  are left out, of a planned one only those without production. The power cap per day comes from `pyracast.plants.layout.method_cap_mw` —
  `min(export_limit_mw, inverter_capacity_mw)` on `net_export` (using `export_limit_mw` when inverter
  capacity is unknown) and `inverter_capacity_mw` on `ac_generation` — also during partial outages.
- Meter hours of an unrecorded [proven stop](flows/full-stops.md), dim hours beside it included, are left out
  once a later reading shows production, unless a battery or another source feeds the meter
  (`src/pyracast/method_forecasts/standing_hours.py`). Zeros of a plant that a person says was running are
  left out at once, and only that answer recomputes. An hour corrected to production is learnt. The issue
  records these spans for its replay.
- `measurement_basis` is not dated, so changing the meter point re-caps the whole history.
- An array's share is of the DC in service, so a past partial outage derates every array alike.
- All arrays share one power cap; per-inverter clipping (around 1% on clear days) is not modelled.
- Night hours are 0 MW. A daylight hour without an estimate is missing, never zero.
- A day that lacks members or history returns no hours and a status naming why
  (`src/pyracast/forecast_method/open_blend.py`). No forecast is issued from the physical chain alone: the
  meter history must reach the level thresholds (`pyracast.forecast_method.levels.MIN_METER_DAYS`,
  `MIN_METER_HOURS`, with the `METER_LAG_DAYS` lag). The analog and
  low-sun boundary is `pyracast.forecast_method.analog.MIN_REFERENCE_SHARE` of the target day's cap, for that
  day and its history; each historical day keeps its own cap for fitting, clipping, censoring and inversion.

## Levels and blend
- Each weather model gets its own level fitted against meter energy; their mean has equal weights. An
  hour needs at least `pyracast.forecast_method.blend.MIN_MEMBERS` models.
- A target day D uses only meter readings up to D minus `pyracast.forecast_method.levels.METER_LAG_DAYS` and
  the level fitted on them.
- Meter readings near the export limit (`pyracast.forecast_method.analog.PLATEAU_SHARE`) count as capped.
- With too few levels after a weather model is replaced, a day can still use the original models
  if they meet the level and analog history thresholds.
- An issued day records its hourly output after each step with its daylight mask
  (`pyracast.forecast_method.contract.DayStages`), or is issued without them.

## A part of the plant out
A plant that reaches its cap loses less than the panels that are out: what the cap would have cut makes up for
some of it. So each hour with a recorded partial loss takes from the whole plant's forecast W
(`src/pyracast/shared_correction/part_out.py`):

`min(R, W × L / B)`, with B the mean of `min(u, cap)` and L the mean of `min(f × u, R)`

- u are the hour's steps of the base before the cap, on both records; f is the share of the panels in service,
  R the cap; with stations out at most the inverter AC in service, or their share off the cap where no
  inverter power is on record.
- Where the cap cuts nothing, the base is under 1 % of the cap or an hour has none, it is `min(R, f × W)`.
- An hour without a loss keeps its figure bit for bit. Full outages are laid over the result.
- The issue keeps the whole plant's day and the losses it counted (`stages["whole_plant"]`), from which
  [the other figure](flows/forecast-and-comparison.md#which-issue-a-day-shows) comes without a second calculation.

## Versions
From the seventh counted day on `open-blend-v7` (`src/pyracast/shared_correction/`) makes every day. Where it
fails or withholds a live day the next in `pyracast.method_forecasts.issue.SERVED` answers: `open-blend-v6`,
then the uncorrected base of the present version. A past day withheld has the base; a fault is tried three times.
- The day after tomorrow, which no [weather centre's run](flows/weather-centres.md) reaches, is corrected without
  one. Other days need the ensemble or the Met Office run.
- An issue records the fits, with K and the share where its readings were old, or the base that made it. Replays
  keep to them; an update they cannot answer takes the next in `SERVED`. Diagnostics say why a day has
  the base (`correction_withheld`) and mark a live one that the first version may still answer (`reserve_for`).
- Turn back by naming the version before in `PRESENT_VERSION` (`src/pyracast/plants/present_version.py`), which
  `SERVED` begins with. A later version or fit is shown and mailed, recomputed when the day's power changes
  or an administrator [renews the past](flows/retrospective-values.md).
- The base is the mean of two runs of one step, levels included: on the whole record, and on its
  last `pyracast.shared_correction.repaired_base.RECENT_DAYS` counted days. A day counts with three usable
  daylight hours for two weather models.
  The first level also applies before its day. The analog uses an eighth of the record as neighbours, 30 to 300. Under
  `pyracast.shared_correction.repaired_base.MIN_SIMILAR_HOURS` hours the levelled blend is issued; only a day
  without two models or two levels is refused.
- The level makes up for a panel power too low; sound plants reach 1.13. A mean above
  `pyracast.method_forecasts.power_level.WARNED_LEVEL` warns; from
  `pyracast.shared_correction.version.MAX_MEAN_LEVEL` on it stops the day:
  power, direction, unit or meter point is wrong.
- In a past hour with stations recorded out its power cap is at most the inverter AC still in service
  (`pyracast.incidents.capacity_timeline.CapacityInService.inverter_ac_mw`). Without inverter AC on record, or
  with only panels out, the cap stays.
- A correction stays between zero and the cap. An hour with the sun under 5 degrees keeps the base.
  Inputs outside what was learnt, such as a DC-to-cap ratio not in 1.13 to 1.80, withhold it.
- `open-blend-v6` adds the ECMWF ensemble's mean power and the Met Office run, which replaces the American model
  where held, to the blend. It issues the mean of what trees and a net make of that base;
  the net sees the whole day and the clouds.
- `open-blend-v7` adds WeatherNext 3 to that base. Half comes from trees that also read what that base missed
  here by hour over the last 28 days, a quarter each from trees that do not and from the net. Without a
  known miss in the 16 days before, the last two answer alone, half each.
- From 180 counted days on it leans by 1 - 2^(-K/30) to its own forecast at the median level of the year before
  the last reading, also one left out for an outage, which is K days older than the newest it could know
  (`src/pyracast/shared_correction/old_readings.py`).
- A version holds fits by the first day they answer for (`src/pyracast/shared_correction/centre_version.py`), so
  that none makes a day whose production it saw. A new fit adds a line; files stay for good.

## Weather-to-power chain
- GHI, DNI and DHI are means over the hour in W/m²; temperature and wind are instants at the hour's end, held
  for that hour. Missing wind uses 1 m/s; any other missing input blanks the hour.
- The sun's position is taken at six ten-minute midpoints per hour. The hourly GHI and DNI are shaped within
  the hour by the clear-sky profile, beam light is cut below the true horizon and diffuse light closes the sum.
- Each array's plane, cell temperature and DC power use its own module and thermal values, only in the
  hours its layout is in force. The power is summed per ten-minute sub-step before the levels and the cap.
- A fixed plane keeps its orientation at night; a tracker lies flat. A tracker backtracks only when declared
  to; self-shading between fixed ground rows is not modelled. Rotation and transposition use the apparent
  zenith.
- The cell is heated by the array's effective irradiance, after the optical losses. A negative wind speed is
  refused where an array's heat loss depends on wind.
- Power is floored at zero.
- At issuance, `src/pyracast/forecast_method/quarters.py` disaggregates each issued hour into four
  `"15"` quarters by uncapped five-minute clear-sky power share inside that hour, capping each quarter
  at the in-service limit with the excess redistributed so the four quarters sum exactly to the hour.
- The solar code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares fixed and tracking arrays with pvlib's models composed in this sequence, and
  `tests/fixtures/forecast_method/` pins its results.
