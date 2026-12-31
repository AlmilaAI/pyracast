# Country copy of older runs

Open-Meteo's public store drops a run after `STORE_HISTORY_DAYS`; a plant needs a year of them, or
more (`days_beyond_a_year`). ECMWF's own files stay public, so production keeps their 00 and 18 UTC
IFS and AIFS runs for all of Türkiye. The same filler keeps WeatherNext's dawn runs from `FIRST_ARCHIVED_DAY` until
its first live one.

## Where

- `src/pyracast/weather_centres/country.py` — box, fields, steps and packing.
- `src/pyracast/weather_centres/country_runs.py` — wanted runs, filling and reading (`CountryRun`).
- `src/pyracast/weather_centres/reading/country_run.py` — decoder of the GRIB files.
- `src/pyracast/weather_centres/archive.py` — WeatherNext's archive: wanted runs and its opening.
- `src/pyracast/method_forecasts/archived_weather.py` — past days renewed, waiting and failed.

## How it works

1. **Filling:** `collect_country_run` copies runs older than `COPY_AFTER`, newest first one at
   a time, over Google, then AWS: behind other background work, slower while past days are
   calculated (`COUNTRY_RUN_PAUSE`), and not between 08:20 and 10:00 Istanbul time. The worker
   asks again what goes first; a run put off for that has not failed. A failed one waits longer
   each time, at most a week.
2. **Reading:** the store lane of [new history](hosted-weather.md) takes these runs like those of
   the public store, which still gives ground and grid heights. They cost no call. A run that
   the copy lacks is asked from the free host.
3. **Still from the free host:** older ICON and GFS runs, and the days before April 2026 at a
   fixed lead: up to `DAYS_A_REQUEST` that follow one another in one call, each judged and stored
   alone. After a failure or a wrong answer each day is asked alone.
4. **Past days wait** for the plant's whole weather history, but not for runs that wait for the
   checks of this morning (`past_days_may_begin`), judged each time.
5. **WeatherNext's archive** goes first, into `WeatherNextBox`, but never between 08:20 and 15:30
   Istanbul time, nor while a past day is due or calculated or a live run is on its way; ECMWF's
   runs use that time. Nothing reads it until `PYRACAST_WEATHERNEXT_PAST` is `read` and all runs
   are held. Then live forecasts learn from them, and a plant that has them all gets its
   earlier estimates of days until 28 August 2026 anew.

## Must hold

- A held run is never replaced. Each reading checks the row's digest; a damaged row
  (`country_run_damaged`) counts as missing and is read again.
- Light outside the bounds of [weather-centres](weather-centres.md) anywhere in the country
  refuses the whole run. What lies within one packing step of ECMWF's coarse sums is rounding
  and is kept.
- ECMWF's open files have no clouds.
- Values equal those of the public store: cells, formulas, rounding.
- The archive was written in one go in August 2026: its rows carry the run's usual arrival, which
  teaches no arrival habit, and the true time as `written_at`.
- Only this filler downloads for days before the first live run. A cell that a box lacks stays
  missing.
- Emptying the switch stops new cuts and renewals only.

## Check

- Settings, Weather sources: runs kept of those wanted, and the archive's past days.
- Alarm `older_weather_unread`: a source's readings kept no run for three days.
