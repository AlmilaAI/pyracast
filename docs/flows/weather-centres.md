# Runs of the weather centres

Collecting public ICON, ECMWF ensemble/cloud layers, Met Office, WeatherNext and live
open-store IFS/AIFS/GFS runs for [FORECAST_METHOD.md](../FORECAST_METHOD.md#versions).

## Where

- `src/pyracast/weather_centres/collection.py`, `reads.py`, `runs.py` (`LAST_LOOK_UTC`),
  `state.py`, `schedule.py` — collection, persistent retries/refusals and arrival cadence.
- `src/pyracast/weather_centres/reading/`, `src/pyracast/weather_centres/reading/roads.py` —
  decoders and road routing.
- `src/pyracast/weather_centres/point_history.py` — new-point cloud/WeatherNext history.
- `src/pyracast/method_forecasts/centre_weather.py` — forecast selection and replay pinning.

## How it works

1. **Eligibility:** live public runs serve approved external plants with a computable target
   (even during delivery pauses or history stops); one suffices for a shared point. Only the governing paid feed authorizes history. WeatherNext requires live demand
   even on the free route.
2. **Collection and decoding:** lost messages leave runs eligible; `state.py` persists retries,
   road waits and per-point refusals. `schedule.py` learns cadence from recent arrivals per
   source and cycle; in the morning email window only the mail's runs start. Live runs precede history. Each decoder
   runs in a lowest-priority subprocess with time and memory limits.
3. **Storage and pinning:** runs belong to the day after `LAST_LOOK_UTC`. Cloud layers and
   WeatherNext append immutable parts for new points; `centre_weather.py` selects the newest
   eligible run and pins the lowest-numbered usable part for replay. Live open-store IFS/AIFS
   and GFS runs store into [hosted weather](hosted-weather.md).
4. **New locations (`point_history.py`):** a new location's retrospective past waits until
   cloud/WeatherNext history has values or recorded gaps and hosted history completes (a stalled
   archive blocks no past).

## Must hold

- **Intake validation:** cap each interval at top-of-atmosphere beam and compare daily energy
  against horizontal reference (ensemble darkness uses member mean); refused points leave gaps.
  Met Office's `light_is` distinguishes hourly means from instants (instants keep range
  checks). Slow reads fall back to base.
- **Damaged rows:** a row whose numbers miss their digest costs one forecast its correction,
  is deleted (`centre_run_damaged`) and read again.
- **WeatherNext and hosted reserve:** try Google's public files first; verify units and
  embedded `init_time` before bulk reads (never rewrite `init_time` — it detects stale copies).
  Runs written after their day began leave gaps; those of the [archive](country-weather.md)
  count from their usual arrival (`weathernext_arrival`). Hosted reserves lack embedded
  `init_time`, so metadata must match the requested run before and after fetch and shared
  points must differ from other runs that day.
- **Cycle ordering and retries:** after Istanbul midnight, yesterday's 18 UTC commits today
  before tomorrow; 00 UTC reads tomorrow first and renews today only at points supplied by
  public files; 12 UTC reads day+2 first for correction history. Re-checking refused points
  downloads only changed strong object tags; repeated refusals settle a gap across restarts.
- **Gaps:** a whole ensemble, Met Office or WeatherNext run without values is asked for again
  each time its age doubles; only values published in time replace the gap.
- **Silence monitoring (`weather_centre_silent`):** watches from `WATCH_FROM`, alerting once
  per source at the earlier of decision deadline or learned delay bound
  ([fault-mails.md](fault-mails.md)). Only DWD establishes ICON timing (hosted ICON may clear
  silence); point availability alone never clears silence.
- **Retiring a source:** keep its enum number, migration and rows (for ICON, remove `Road.DWD`
  from `ROADS` in `src/pyracast/openmeteo/access.py`). Compare hourly accuracy across upstream
  [ECMWF](https://www.ecmwf.int/en/forecasts/documentation-and-support/changes-ecmwf-model)
  and [Met Office](https://datahub.metoffice.gov.uk/support/changes-and-updates) cycle updates.
