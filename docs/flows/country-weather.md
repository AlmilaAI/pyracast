# Country copy of older runs

Open-Meteo drops runs after `STORE_HISTORY_DAYS`. Plants need a year or more
(`days_beyond_a_year`). The country copy keeps ECMWF IFS and AIFS 00 and 18 UTC from
30 December 2025 with `all`, plus WeatherNext dawn runs and `rest_of_the_archive`.

## Where

- `src/pyracast/weather_centres/country.py` — box, fields, steps and packing.
- `src/pyracast/weather_centres/country_runs.py` — wanted runs, filling and reading (`CountryRun`).
- `src/pyracast/weather_centres/reading/country_run.py` — GRIB decoder.
- `src/pyracast/weather_centres/archive.py` — WeatherNext's archive: wanted runs and its opening.
- `src/pyracast/method_forecasts/archived_weather.py` — past days renewed, waiting and failed.

## How it works

1. **Filling:** `collect_country_run` copies runs older than `COPY_AFTER`, newest first one at
   a time, over Google, then AWS: behind other background work, slower while past days are
   calculated (`COUNTRY_RUN_PAUSE`), and not between 08:20 and 10:00 Istanbul time. A
   failed run waits longer each time, at most a week. After `COUNTS_AS_MISSING_AFTER` failures
   [earlier days](weather-extensions.md) go on without it; those calculated so stay as they are.
2. **Reading** takes these runs locally at no charge. The public store supplies heights.
3. **Free host** supplies later gaps, older ICON and GFS and fixed leads before April 2026.
   Batch up to `DAYS_A_REQUEST` days. Store each separately and retry failures singly.
4. **Past days wait** for the plant's whole weather history, not for this morning's checks
   (`past_days_may_begin`).
5. **WeatherNext's archive** goes first, into `WeatherNextBox`, but never between 08:20 and 15:30
   Istanbul time, nor while a past day is due or calculated or a live run is on its way; ECMWF's
   runs use that time. Nothing reads it until `PYRACAST_WEATHERNEXT_PAST` is `read` and its first
   part whole; then forecasts learn from it. The rest opens with `all`, once both parts are whole,
   and a plant that has it all gets its [past days](retrospective-values.md) anew. A later plant
   is cut from the live 00 UTC boxes too (`past_runs`).
6. **Near hours** come last with `all`. The same filler and retries restore missing 18 UTC
   slices from 2026 into `WeatherNextRenewal`. Live collection keeps these slices. Only the
   corresponding intraday estimate waits for one, until held or counted missing.

## Must hold

- A held run is never replaced. One that is damaged or no weather is read again.
- Light outside the bounds of [weather-centres](weather-centres.md) anywhere in the country
  refuses the whole run. One packing step of ECMWF's coarse sums is rounding.
- ECMWF's open files have no clouds.
- Values equal the public store's: cells, formulas, rounding.
- The archive until 28 August 2026 was written in one go: its rows carry the run's usual arrival,
  which teaches no arrival habit, and the true time as `written_at`.
- Only this filler downloads for days before the first live run. A cell that a box lacks stays
  missing.
- Emptying the switch stops only new cuts and renewals.

## Check

- Settings, Weather sources: runs kept of those wanted, and the archive's past days.
- Alarm `older_weather_unread`: for three days a source's readings kept no run, or one counts as
  missing.
