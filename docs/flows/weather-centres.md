# Runs of the weather centres

Five sources are read and kept. The forecast uses the German ICON run of 00 UTC at the weather points of the
plants. [Version `open-blend-v7`](../FORECAST_METHOD.md#versions) also uses ten members of the ECMWF ensemble and
the Met Office global model over one box around every plant, and at the weather points the cloud layers of the
ECMWF 9 km model and the mean of Google's WeatherNext 3.

- The ICON run is often there before the hosted service has it. Its light, temperature and wind equal the hosted
  answer to the last digit, in the hours with sun. A forecast
  [asks for it](hosted-weather.md#access-and-requests) after the paid service.
- Each stored run can have several immutable parts. Clouds and WeatherNext add parts for newly approved
  points. The forecast reads the newest run that covers its point and keeps the part it used for replay.
- A run belongs to the day after its last look (`LAST_LOOK_UTC` in `src/pyracast/weather_centres/runs.py`). One
  that came later is kept with its time: its own day reads it from then on, while later days learn from the
  run that morning had, as the corrections did. An unreachable road is asked again after other old runs
  had their turn.
- The job has no row and no lease: the run that is not kept yet is the work, so a lost message is sent again.
  `collect_centre_run` reads one run at a time, the day ahead first, then the days a forecast looks back for
  similar hours. Nothing starts that could still run in the update window. The one exception is the Met Office
  run of 00 UTC, which arrives minutes before the last look: its reading waits for it on one road and ends
  there. The evening run stands in until then.
- Each reading of files is a process of its own at the lowest priority, with limits of time and memory
  (`src/pyracast/weather_centres/reading`), since damaged bytes can crash a decoder.
- Met Office values changed with one run from the mean of the hour after the stamp to the light at the stamp.
  The files do not say so; the stored layout does (`light_is`).
- A forecast reads the newest run in hand for each day and waits for none
  (`src/pyracast/method_forecasts/centre_weather.py`). Its issue records the runs; a replay or an update reads
  those again. The replay of an issue without them reads what had come when it was made. A reading that takes
  too long leaves a live day to the base. A damaged row fails only the versions that read its source, and one
  version's replay on another's issue reads the sources that this one lacks as they stood then.
- WeatherNext uses the open copy of Google's files first. The reader checks the sun and takes the latest
  file generation as publication time. Without generation headers it uses the reading time. The public copy
  has served older files, with no guaranteed retention. A historical run written after its
  morning cutoff leaves a gap. The collector keeps a packed Türkiye box and cuts new points from it. For
  past days it collects the dawn run, with the evening run as reserve.
- The paid WeatherNext service is the live reserve. It holds its newest run and its note must name the
  wanted run before and after the answer. The values at shared points must differ from the other runs of
  that day. The pre-bid round also needs complete coverage before its cutoff and uses the midnight run
  for tomorrow alone.
- The public cloud store has a rolling archive. Older named cloud runs are bought in one request for the
  missing points, through the paid service's reservation and accounting. A receipt that may have been
  sent protects those points against another charge after a restart. The paid cloud archive supplies the
  run initialisation time. Its publication time is recorded as the time the answer was received.
- A new location's past starts once the cloud and WeatherNext runs at that point have values or a recorded
  gap and its hosted weather history is ready. The forecast of tomorrow uses what is already held.
- To stop a source, stop asking for it and take it out of the light sources in
  `src/pyracast/weather_centres/reads.py`. Its number, migration and rows stay: code that does not know the source
  of a stored row collects nothing. So never revert the code of the German ICON run: take
  `Road.DWD` out of `ROADS` (`src/pyracast/openmeteo/access.py`).
- A failure leaves a warning in the log. The ensemble, the Met Office or WeatherNext, once it brought a run,
  raises `weather_centre_silent` when none came in time for the last three days; for the ICON run the other
  roads stand in. Console Settings, under Weather history, names each source's last run and its days held,
  late and missing.
