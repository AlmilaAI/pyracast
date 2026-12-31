# The forecast method

[Issuance timing](flows/forecast-issuance.md) · [Weather centres](flows/weather-centres.md)

## Where

| Area | Path |
| --- | --- |
| Core physics, levels, analog, open blend | `src/pyracast/forecast_method/` |
| Production `open-blend-v6`/`v7`, part-out, old readings | `src/pyracast/shared_correction/` |
| Issuance, kept-past, standing hours, retries | `src/pyracast/method_forecasts/` |
| Active version switch (`PRESENT_VERSION`) | `src/pyracast/plants/present_version.py` |

## Conventions

- Pure and deterministic: no clock or Pyracast imports in `src/pyracast/forecast_method/`. Only changes altering released figures require a new version; past issues keep theirs.
- Dated layouts (`pyracast.forecast_method.contract.DatedLayout`) support fixed, horizontal single-axis and dual-axis arrays. Other mounts [refuse issuance](flows/forecast-issuance.md).
- Days follow plant local time (23- and 25-hour DST days). Readings keep 15/30/60-min intervals; calculation is hourly; plant settings set delivery interval and contracts set market periods.
- Historical DC reflects in-service equipment (`pyracast.incidents.capacity_in_service`). Forecast whole plant [then apply losses](#a-part-of-the-plant-out). On net export, exclude hours overlapping a grid limit (even with positive production) while keeping readings for age. Exclude full stops (planned ones only when production is zero).
- After resumption, exclude unrecorded [proven stops](flows/full-stops.md) and adjacent dim hours unless storage/another source feeds the meter (`src/pyracast/method_forecasts/standing_hours.py`). Confirmed false zeros exclude immediately and trigger recomputation; positive revisions count.
- Verified solar-only net exports exclude provisional hours 1–2 h early when settlement confirms it, or learn them [in settled terms](flows/settled-terms.md) (exclusions age readings; replays keep both).
- `pyracast.plants.layout.method_cap_mw` caps all arrays per day (net export: lesser known export or inverter limit; AC generation: inverter capacity). Changing undated `measurement_basis` recaps history. Per-inverter clipping is unmodelled.
- Night power is zero; missing daylight stays missing. Insufficient members/history yields a status without hours (`src/pyracast/forecast_method/open_blend.py`). Issuance requires `pyracast.forecast_method.levels.MIN_METER_DAYS` and `MIN_METER_HOURS` after `METER_LAG_DAYS`. Analog/low-sun boundary uses target cap × `pyracast.forecast_method.analog.MIN_REFERENCE_SHARE`; fitting, clipping, censoring and inversion use each day's own cap.

## Levels and blend

- Fit each model against meter energy. Blend ≥`pyracast.forecast_method.blend.MIN_MEMBERS` models equally.
- Day D learns through D − `pyracast.forecast_method.levels.METER_LAG_DAYS`. Rounds of v7 on D, except the morning's, learn through D − 1 where yesterday's readings are complete and credible (`src/pyracast/method_forecasts/yesterday.py`).
- Readings near export cap (`pyracast.forecast_method.analog.PLATEAU_SHARE`) count as capped.
- If replacements lack levels, eligible original models can serve.
- Saving hourly `pyracast.forecast_method.contract.DayStages` never blocks issuance.

## A part of the plant out

For whole-plant forecast `W` and uncapped base steps `u`, let `B = mean(min(u, cap))`, `f` = in-service panel share and `R` = cap. With stations out, reduce `R` to at most remaining inverter AC (or remaining station share of cap if unknown).

- Equipment leaves `P = min(R, W × mean(min(f × u, R)) / B)` (`src/pyracast/shared_correction/part_out.py`), or `min(R, f × W)` without clipping or when `B < 1%` of cap.
- On net export, split equipment forecast into quarters before grid limits; leave hours/quarters unchanged when no limit overlaps daylight (including equipment energy in dark quarters).
- In affected quarters, spread equipment energy over lit seconds, clip to equipment capacity and lowest active grid maximum per span, take min(original, delivered) and sum four quarters for the hour. Issue, return trials and stop replay share these pieces.
- Issue keeps whole-plant hours (`stages["whole_plant"]`) for [the other figure](flows/forecast-and-comparison.md#which-issue-a-day-shows).

## Versions

From counted day 7, `open-blend-v7` serves eligible layouts. For shared fits, on failure or withholding, `pyracast.method_forecasts.issue.SERVED` falls back to `open-blend-v6`, then uncorrected base. Withheld past days keep base; retry budgets live in `src/pyracast/background/retry_policy.py` (`RETROSPECTIVE_UNIT`: 3 total attempts; `METHOD_ISSUE`: 5 total attempts for live slot jobs).

- Only v7 day+2 corrects without ECMWF ensemble or Met Office (`src/pyracast/shared_correction/centre_base.py`).
- Issues freeze fits (with `K` and old-reading share) or base for replay; unanswerable updates fall through `SERVED`. Diagnostics mark base fallbacks (`correction_withheld`) and live days an earlier version stood in for (`reserve_for`).
- Roll back via `PRESENT_VERSION` (`src/pyracast/plants/present_version.py`), which heads `SERVED`. Later versions/fits update on power change or admin [past renewal](flows/retrospective-values.md).
- Base = mean of full-record and recent (`pyracast.shared_correction.repaired_base.RECENT_DAYS`) single-step runs (levels included), falling back to full record if the recent run is unavailable (day counts with >=3 usable daylight hours across >=2 models; first level applies before its day). Analog uses 1/8 of record (30–300 neighbours); below `pyracast.shared_correction.repaired_base.MIN_SIMILAR_HOURS` the levelled blend issues; only days lacking two models or two levels refuse.
- Sound plants reach level ~1.13. Mean level above `pyracast.method_forecasts.power_level.WARNED_LEVEL` warns; from `pyracast.shared_correction.version.MAX_MEAN_LEVEL` up halts the day (bad power/direction/unit/meter point).
- Past hours with stations out cap at recorded in-service inverter AC (`pyracast.incidents.capacity_timeline.CapacityInService.inverter_ac_mw`).
- Corrections stay in `[0, cap]`; sun <5° keeps base; out-of-distribution inputs (e.g. DC-to-cap outside `[1.13, 1.80]`) withhold correction.
- `open-blend-v6` adds ECMWF ensemble mean and Met Office (replacing GFS where held) to base, issuing mean of trees + whole-day cloud-aware net.
- `open-blend-v7` adds WeatherNext 3: 0.5 trees reading last 28 days' hourly base misses + 0.25 trees without + 0.25 net (without a known miss in prior 16 days, last two split 0.5 / 0.5).
- From 180 counted days, output leans by `1 - 2^(-K/30)` toward its own forecast at the median level of the year preceding the last reading (including outage-excluded ones) `K` days older than newest knowable (`src/pyracast/shared_correction/old_readings.py`).
- Fits key by first served day (`src/pyracast/shared_correction/centre_version.py`) so none predicts training production; new fits append and old files stay immutable.

## Weather-to-power chain

- GHI, DNI and DHI are hourly means (W/m²); temperature and wind are end-of-hour instants held across the hour. Missing wind defaults to 1 m/s; any other missing input blanks the hour.
- Sun position evaluates at six 10-minute midpoints/hour; clear-sky profile shapes GHI/DNI, beam cuts below true horizon and diffuse closes the sum.
- Sum array DC powers at each midpoint before levels and cap, using individual geometry and thermal properties.
- Fixed planes hold orientation at night; trackers lie flat and backtrack only when declared; fixed-row self-shading is unmodelled. Rotation/transposition use apparent zenith; power floors at zero.
- Cell heating uses effective irradiance after optical losses; negative wind is refused when heat loss depends on wind.
- `src/pyracast/forecast_method/quarters.py` splits hours by uncapped 5-minute clear-sky share, redistributing excess above in-service limits for exact quarter conservation.
- Derived from pvlib (`src/pyracast/forecast_method/LICENSE-pvlib.txt`); `scripts/check_scientific.py` and `tests/fixtures/forecast_method/` pin parity.

### Dual-axis tracking

Face the [apparent sun](https://pvlib-python.readthedocs.io/en/v0.16.1/gallery/solar-tracking/plot_dual_axis_tracking.html) over 360° clockwise from north. Tilt by apparent zenith up to 60°, flat from 90°, heading east when flat. [Omitting shading, backtracking and wind stow](PLANTS.md#dual-axis-declarations) can overestimate production. Annual pvlib checks lack measured validation.

Any dual share on the local target day uses v7 base with local learning. Neither shared tracker classification is validated. Skip kept corrections, centres, fits and old-reading blending. Record `corrected=false`, `correction_withheld=dual_axis`, without reserve or centre-only refresh.
