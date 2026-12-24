# Runs of the weather centres

Three more sources are collected and kept for the forecast of tomorrow
([version `open-blend-v6`](../FORECAST_METHOD.md)): ten members of the ECMWF ensemble and the Met Office global
model over one box around every plant, and the cloud layers of the ECMWF 9 km model at the weather points of
the plants. All are free public files.

- `CentreRun` holds one row a run: its road, times, size and digest, and the packed values with the meaning of
  their axes, or why there are none (`src/pyracast/weather_centres/models.py`). A first row is never replaced.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`). One
  that came to the source later is a gap named late and keeps its arrival. Only an answer of every road
  makes a gap; a road that cannot be reached is asked again, for an old run after all others had their turn.
- The job has no row and no lease: the run that is not kept yet is the work, so a lost message is sent again.
  `collect_centre_run` reads one run at a time, the day ahead first, then `HISTORY_DAYS` back, which is what a
  forecast looks back for similar hours. Nothing starts that could still run in the update window. The one
  exception is the Met Office run of 00 UTC, which arrives minutes before the last look: its reading waits
  for it on one road and ends at the last look. The evening run stands in until that one is kept.
- Each reading is a process of its own at the lowest priority, with limits of time and memory
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Met Office values changed their clock with one run, from the mean of the hour that begins at the stamp to
  the light at the stamp. The files do not say so; the stored layout does (`light_is`).
- A forecast reads the newest run in hand for each day and waits for none
  (`src/pyracast/method_forecasts/centre_weather.py`). Its issue records the runs' ids, one digest over them, and
  the start, road and digest of tomorrow's; a replay or an update reads those again. The replay of an issue
  without them reads what had come to the sources when it was made. A reading that takes too long leaves
  tomorrow to the version before.
- Failures leave a warning in the log and no alarm. Console Settings, under Weather history, names the last
  run of each source, its arrival, and the days held and missing.
