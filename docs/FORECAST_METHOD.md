# The forecast method

`src/pyracast/forecast_method/` estimates hourly generation from Open-Meteo models and plant
readings. [Forecast issuance](flows/forecast-issuance.md) covers timing and inputs.

## Conventions
- The calculation has no clock or Pyracast dependencies. Identical inputs give identical figures.
  Only changes affecting released figures require a new version. Past issues keep theirs.
- Dated layouts (`pyracast.forecast_method.contract.DatedLayout`) support fixed and horizontal
  single-axis arrays (`pyracast.forecast_method.contract.PanelArray`). Other layouts receive
  [one refusal status](flows/forecast-issuance.md).
- Days follow plant time, including 23- and 25-hour daylight-saving days. Each reading
  retains its 15-, 30- or 60-minute interval. Calculation is hourly. Plant settings determine
  delivery intervals and contracts determine market periods.
- Historical DC reflects equipment in service (`pyracast.incidents.capacity_in_service`).
  Forecast the whole plant [then apply losses](#a-part-of-the-plant-out).
  Learn from equipment losses and unknown effects. For net export, exclude hours overlapping a
  grid limit even with positive production, but retain readings for age. Exclude full stops, planned ones only
  during hours without production.
- After production resumes, exclude unrecorded [proven stops](flows/full-stops.md) and adjacent
  dim hours unless storage or another source feeds the meter
  (`src/pyracast/method_forecasts/standing_hours.py`). A confirmed running plant's false zeros
  are excluded immediately and trigger recomputation. Corrections to positive production count.
- Verified solar-only net exports exclude provisional hours one or two hours early when
  settlement confirms the shift. Exclusions age readings. Replay preserves exclusions or
  fallback to ordinary history.
- `pyracast.plants.layout.method_cap_mw` caps all arrays together each day. Net export uses
  the lower known export or inverter limit. AC generation uses inverter capacity.
  Changing the undated `measurement_basis` recaps all history. Individual inverter clipping is unmodelled.
- Night power is zero. Missing daylight estimates stay missing. Insufficient members or history
  yield a status without hours (`src/pyracast/forecast_method/open_blend.py`).
  Issuance requires `pyracast.forecast_method.levels.MIN_METER_DAYS` and `MIN_METER_HOURS`
  after `METER_LAG_DAYS`. The analog and low-sun boundary uses the target cap times
  `pyracast.forecast_method.analog.MIN_REFERENCE_SHARE` throughout history. Fitting, clipping,
  censoring and inversion use each day's own cap.

## Levels and blend
- Each weather model fits its own level against meter energy; their mean uses equal weights. On earlier
  bases, weights tuned by region, sky or part of day barely moved error (uncertain near zero), and rolling
  weights gave little gain. Hours need at least `pyracast.forecast_method.blend.MIN_MEMBERS` models.
- Day D uses only meter readings through D − `pyracast.forecast_method.levels.METER_LAG_DAYS` and their fitted level.
- Meter readings near the export limit (`pyracast.forecast_method.analog.PLATEAU_SHARE`) count as capped.
- After a weather-model replacement with too few levels, a day may use the original models if they meet history thresholds.
- An issued day records its hours after each step (`pyracast.forecast_method.contract.DayStages`).

## A part of the plant out
For whole-plant forecast W and uncapped base steps u, let `B = mean(min(u, cap))`.
Let f be the panel share in service and R the cap. With stations out, reduce R to at most
the remaining inverter AC or, if unknown, the remaining station share of the cap.

- Equipment leaves `P = min(R, W × mean(min(f × u, R)) / B)`
  (`src/pyracast/shared_correction/part_out.py`). Without clipping or with B below 1% of
  the cap, use `min(R, f × W)`.
- On net export, allocate the equipment forecast to quarters before applying grid limits.
  Keep an hour or quarter unchanged when no limit overlaps its daylight, including any
  equipment energy allocated to a dark quarter.
- In affected quarters, spread each equipment piece over its lit seconds, clip power to
  equipment capacity and the lowest active grid maximum per span, and take the lesser of
  original and delivered energy. Sum four quarters for the hour. Issue, return trials and
  stop replay share these delivered pieces.
- The issue keeps the whole plant's day (`stages["whole_plant"]`) for
  [the other figure](flows/forecast-and-comparison.md#which-issue-a-day-shows).

## Versions
From the seventh counted day, `open-blend-v7` (`src/pyracast/shared_correction/`) issues every day. On failure
or a withheld live day, `pyracast.method_forecasts.issue.SERVED` falls back to `open-blend-v6`, then the
present uncorrected base. Withheld past days keep the base; faults retry three times.
- The day after tomorrow, beyond [weather centre runs](flows/weather-centres.md), corrects without one;
  other days need the ensemble or Met Office run.
- Issues record their fits (with K and old-reading share) or base. Replays keep them; unanswerable updates
  take the next in `SERVED`. Diagnostics explain base fallbacks (`correction_withheld`) and mark live days
  the first version may still answer (`reserve_for`).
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
- The cap of a past hour with stations out is at most the inverter AC still in service, where it is on record
  (`pyracast.incidents.capacity_timeline.CapacityInService.inverter_ac_mw`).
- A correction stays between zero and the cap. An hour with the sun under 5 degrees keeps the base.
  Inputs outside what was learnt, such as a DC-to-cap ratio not in 1.13 to 1.80, withhold it.
- `open-blend-v6` adds the ECMWF ensemble's mean power and the Met Office run, which replaces the American model
  where held, to the blend. It issues the mean of what trees and a net make of that base;
  the net sees the whole day and the clouds.
- `open-blend-v7` adds WeatherNext 3 to that base. Half comes from trees that also read what that base missed
  here by hour over the last 28 days, a quarter each from trees that do not and from the net. Without a
  known miss in the 16 days before, the last two answer alone, half each.
- Tried without gain: splitting trees by mounting while sharing the net raised hourly error (keep distinct
  fixed and tracking geometry with one shared correction); two-day-old shower and instability fields gave no
  clear warm-season gain (intervals crossed zero); carrying part of this morning's miss into tomorrow—even
  with a ten-minute feed—helped the fleet over fifteen months but lost money in the holdout winter through
  one very large plant (revisit only when a live feed exists).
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
  zenith. Power is floored at zero.
- The cell is heated by the array's effective irradiance, after the optical losses. A negative wind speed is
  refused where an array's heat loss depends on wind.
- At issuance, `src/pyracast/forecast_method/quarters.py` disaggregates each issued hour into four
  `"15"` quarters by uncapped five-minute clear-sky power share inside that hour, capping each quarter
  at the in-service limit with the excess redistributed so the four quarters sum exactly to the hour.
- The solar code derives from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`). CI's
  scientific check compares fixed and tracking arrays with pvlib's models composed in this sequence, and
  `tests/fixtures/forecast_method/` pins its results.
