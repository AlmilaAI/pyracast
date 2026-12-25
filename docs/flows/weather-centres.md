# Runs of the weather centres

Five sources are read and kept, four of them from free public files. The forecast uses the German ICON run of
00 UTC, read at the weather points of the plants. The forecast of tomorrow
([version `open-blend-v7`](../FORECAST_METHOD.md)) also uses ten members of the ECMWF ensemble and the Met
Office global model over one box around every plant, the cloud layers of the ECMWF 9 km model at the
weather points, and the mean of Google's WeatherNext 3 at the weather points.

- The ICON run is there about three hours after its start, often before the hosted service has it. Its light,
  temperature and wind equal the hosted answer to the last digit, in the hours with sun. A forecast
  [asks for it](hosted-weather.md#access-and-requests) after the paid service; without it the other roads
  are asked as before.
- `CentreRun` holds one row a run: its road, times, size and digest, and the packed values with the meaning of
  their axes, or why there are none (`src/pyracast/weather_centres/models.py`). A first row is never replaced.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`). One
  that came later is kept with its time: its own day reads it from then on, while later days learn from the
  run that morning had, as the corrections did. Only an answer of every road makes a gap; a road
  that cannot be reached is asked again, for an old run after all others had their turn.
- The job has no row and no lease: the run that is not kept yet is the work, so a lost message is sent again.
  `collect_centre_run` reads one run at a time, the day ahead first, then `HISTORY_DAYS` back, which is what a
  forecast looks back for similar hours. Nothing starts that could still run in the update window. The one
  exception is the Met Office run of 00 UTC, which arrives minutes before the last look: its reading waits
  for it on one road and ends at the last look. The evening run stands in until that one is kept.
- Each reading of files is a process of its own at the lowest priority, with limits of time and memory
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Met Office values changed their clock with one run, from the mean of the hour that begins at the stamp to
  the light at the stamp. The files do not say so; the stored layout does (`light_is`).
- A forecast reads the newest run in hand for each day and waits for none
  (`src/pyracast/method_forecasts/centre_weather.py`). Its issue records the runs' ids, one digest over them, and
  the start, road and digest of tomorrow's; a replay or an update reads those again. The replay of an issue
  without them reads what had come to the sources when it was made. A reading that takes too long leaves
  tomorrow to the version before. A damaged row fails only the versions that read its source, and one version's
  replay on another's issue reads the sources that this one lacks as they stood then.
- WeatherNext comes over the paid weather service (`src/pyracast/openmeteo/ensemble_mean.py`), which holds only its
  newest run and does not name it beside the values. The service's note must name the wanted run before and
  after the answer, and the numbers must differ from the other run of that day at the points both hold; the run
  is thus inferred, not proven. A run that was replaced, or not read by the last look, is a gap at once.
  A point without a whole day is left out and not asked again: its plants go without this source. The log's
  `centre_run_kept` counts the points asked and kept, none for a gap.
- Its requests are metered as morning work. A refusal, limit or price of its address stays on the receipt and
  never closes the paid road; while the account itself is refused or paused it is not asked.
- To stop a source, stop asking for it and take it out of the light sources in
  `src/pyracast/weather_centres/reads.py`. Its number, migration and rows stay: code that does not know the source
  of a stored row collects nothing. So never take the German ICON run back by reverting its code: take
  `Road.DWD` out of `ROADS` (`src/pyracast/openmeteo/access.py`).
- A failure leaves a warning in the log. The ensemble, the Met Office or WeatherNext, once it brought a run,
  raises `weather_centre_silent` when none came in time for the last three days; for the ICON run the other
  roads stand in. Console Settings, under Weather history, names the last run of each source, its arrival, and
  the days held, late and missing.
