# Country copy of older runs

Open-Meteo's public store drops a run after `STORE_HISTORY_DAYS`; a new plant needs a year of
them. ECMWF's own files stay public, so production keeps their 00 and 18 UTC IFS and AIFS runs
for all of Türkiye.

## Where

- `src/pyracast/weather_centres/country.py` — box, fields, steps and packing.
- `src/pyracast/weather_centres/country_runs.py` — wanted runs, filling and reading (`CountryRun`).
- `src/pyracast/weather_centres/reading/country_run.py` — decoder of the GRIB files.

## How it works

1. **Filling:** `collect_country_run` copies runs older than `COPY_AFTER`, newest first and one
   at a time, over Google, then AWS. It goes behind all other background work, slower while past
   days are calculated (`COUNTRY_RUN_PAUSE`), and stops between 08:20 and 10:00 Istanbul time.
   One run is on its way to a worker at a time; the worker asks again what goes first, and a run
   put off for that has not failed. A failed run waits longer each time, at most a week.
2. **Reading:** the store lane of [new history](hosted-weather.md) takes these runs like those of
   the public store, which still gives ground and grid heights. They cost no call and go on while
   the free host is closed or failing. A run that the copy lacks is asked from the free host.

## Must hold

- A held run is never replaced. A row's digest is checked at each reading; a damaged row counts
  as missing and is logged as `country_run_damaged`.
- Light outside the bounds of [weather-centres](weather-centres.md) anywhere in the country
  refuses the whole run. ECMWF's sums are packed coarsely: a fall or a bright dawn within
  one packing step is rounding, and so is a dark step in a storm. It is kept as it is, since the
  hours beside it are interpolated from it.
- Clouds are not in ECMWF's open files: these runs have none.
- Values equal those of the public store: same cells, same formulas, same rounding.

## Check

- Settings, Weather sources: runs kept of those wanted.
