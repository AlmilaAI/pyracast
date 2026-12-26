# Runs of the weather centres

Five sources are read and kept. The forecast uses the German ICON run of 00 UTC at the weather points of the
plants. [Version `open-blend-v7`](../FORECAST_METHOD.md#versions) also uses ten members of the ECMWF ensemble and
the Met Office global model over one box around every plant, and at the weather points the cloud layers of the
ECMWF 9 km model and the mean of Google's WeatherNext 3.

- The ICON run is often there before the hosted service has it. Its light, temperature and wind equal the hosted
  answer to the last digit, in the hours with sun. A forecast
  [asks for it](hosted-weather.md#access-and-requests) after the paid service.
- `CentreRun` (`src/pyracast/weather_centres/models.py`) holds one row a run, with its values or why there are
  none. A first row is never replaced.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`). One
  that came later is kept with its time: its own day reads it from then on, while later days learn from the
  run that morning had, as the corrections did. Only an answer of every road makes a gap; a road
  that cannot be reached is asked again, for an old run after all others had their turn.
- The job has no row and no lease: the run that is not kept yet is the work, so a lost message is sent again.
  `collect_centre_run` reads one run at a time, the day ahead first, then the days a forecast looks back for
  similar hours. Nothing starts that could still run in the update window. The one exception is the Met Office
  run of 00 UTC, which arrives minutes before the last look: its reading waits for it on one road and ends
  there. The evening run stands in until then.
- Each reading of files is a process of its own at the lowest priority, with limits of time and memory
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Compare hourly decision accuracy across model upgrades. [ECMWF cycle history](https://www.ecmwf.int/en/forecasts/documentation-and-support/changes-ecmwf-model), [Met Office notices](https://datahub.metoffice.gov.uk/support/changes-and-updates).
- Met Office's stored layout (`light_is`) distinguishes means for the hour after the stamp from instants.
- A forecast reads the newest run in hand for each day and waits for none
  (`src/pyracast/method_forecasts/centre_weather.py`). Its issue records the runs; a replay or an update reads
  those again. The replay of an issue without them reads what had come when it was made. A reading that takes
  too long leaves a live day to the base. A damaged row fails only the versions that read its source, and one
  version's replay on another's issue reads the sources that this one lacks as they stood then.
- WeatherNext comes over the paid weather service (`src/pyracast/openmeteo/ensemble_mean.py`), which holds
  only its newest run and does not name it beside the values. The service's note must name the wanted run
  before and after the answer, and the numbers must differ from that day's other runs at the points both hold.
  A point without a whole day is left out: its plants go without this source.
- An open copy of Google's files (`src/pyracast/weather_centres/reading/weathernext_files.py`) has a run two
  hours earlier, with the same whole W/m². An hour's file names neither hour nor place, so its light must
  follow the sun; a run is taken whole or not at all, and counts as come once it is read. At dawn the files
  stand in once the paid service has failed for long.
- WeatherNext's pre-bid run (`BID_RUN_HOURS_BEFORE_DAY` in `src/pyracast/weather_centres/runs.py`, 00 UTC)
  comes after the morning's forecast. The files are asked first, then the paid service, only with every
  point, until 14:40 local. Only the pre-bid round reads it for tomorrow (`runs_by_day` with
  `include_bid=True` in `src/pyracast/weather_centres/reads.py`); morning forecasts, correction history,
  silence alarms and console counts keep `_runs_of_the_morning()`.
- A WeatherNext run that was replaced, or not read in its time, is a gap at once.
- The paid requests are metered as morning work. A refusal, limit or price of its address stays on the receipt
  and never closes the paid road; while the account itself is refused or paused it is not asked.
- To stop a source, stop asking for it and take it out of the light sources in
  `src/pyracast/weather_centres/reads.py`. Its number, migration and rows stay: code that does not know the source
  of a stored row collects nothing. So never revert the code of the German ICON run: take
  `Road.DWD` out of `ROADS` (`src/pyracast/openmeteo/access.py`).
- A failure leaves a warning in the log. The ensemble, the Met Office or WeatherNext, once it brought a run,
  raises `weather_centre_silent` when none came in time for the last three days; for the ICON run the other
  roads stand in. Console Settings, under Weather history, names each source's last run and its days held,
  late and missing.
